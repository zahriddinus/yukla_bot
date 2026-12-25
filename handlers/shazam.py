"""
handlers/shazam.py — music recognition (Shazam feature).

Recognizes songs from:
  * voice messages, audio files, video files, video notes
  * song title / artist (text search)
  * song lyrics (text)

Replies with the album cover, title, artist, Spotify / YouTube links
and the lyrics (when available). Results are saved to the history table.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import settings
from database import AsyncSessionLocal
from database import crud
from services.cache import cache_get, cache_set
from services.recognizer import RecognitionError, Recognizer, SongResult, fmt_offset
from middlewares.i18n import resolve_language
from services import speech
from services.signature import branded
from services.task_manager import spawn, user_download_gate
from utils.telegram import (
    safe_answer,
    safe_delete,
    safe_edit,
    safe_send,
    send_processing_message,
    user_id_of,
    user_id_of_callback,
)

logger = logging.getLogger(__name__)

router: Router = Router(name="shazam")

# Shared Shazam client
recognizer = Recognizer()

# Extension used for temporary files of each Telegram media kind
_EXT: dict[str, str] = {
    "voice": ".oga",
    "audio": ".mp3",
    "video": ".mp4",
    "video_note": ".mp4",
}


async def _links_keyboard(song: SongResult, _: Callable[..., str]) -> InlineKeyboardMarkup:
    """Build Spotify / YouTube / Shazam link buttons for a result."""
    rows: list[list[InlineKeyboardButton]] = []

    # Add Download button if YouTube URL is available
    if song.youtube_url:
        token = uuid.uuid4().hex[:16]
        # Store for 1 hour
        await cache_set(f"yt_choice:{token}", (song.youtube_url, f"{song.artist} - {song.title}"), ttl=3600)
        rows.append(
            [InlineKeyboardButton(text=f"🎵 {_('download')}", callback_data=f"yta:{token}")]
        )

    if song.spotify_url:
        rows.append(
            [InlineKeyboardButton(text=_("spotify"), url=song.spotify_url)]
        )
    if song.youtube_url:
        rows.append(
            [InlineKeyboardButton(text=_("youtube"), url=song.youtube_url)]
        )
    if song.shazam_url and song.shazam_url.startswith("http"):
        rows.append(
            [InlineKeyboardButton(text=_("shazam_link"), url=song.shazam_url)]
        )
    # Save to the user's playlist (F12: Musiqa saqlash)
    if song.title or song.artist:
        token = uuid.uuid4().hex[:16]
        summary = {
            "t": song.title,
            "a": song.artist,
            "i": song.image_url,
            "sp": song.spotify_url,
            "y": song.youtube_url,
        }
        await cache_set(f"shzsav:{token}", summary, ttl=3600)
        rows.append(
            [InlineKeyboardButton(text=_('save_song'), callback_data=f"sav:{token}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _download_by_id(
    owner_id: int, bot: Any, file_id: str, kind: str
) -> Path:
    """
    Download a Telegram media file by file_id into the downloads folder.

    Args:
        owner_id: id used to build a unique temporary file name.
        bot: the Bot instance (message.bot).
        file_id: Telegram file identifier.
        kind: one of voice / audio / video / video_note.

    Returns:
        Local file path.
    """
    suffix = _EXT.get(kind, ".bin")
    # Unique name avoids collisions for concurrent users
    path = (
        settings.download_path
        / f"shazam_{owner_id}_{uuid.uuid4().hex[:10]}{suffix}"
    )
    file = await bot.get_file(file_id)
    await bot.download(file, destination=path)
    return path


async def _reply_song(
    message: Message,
    song: SongResult,
    source: str,
    user_id: int,
    _: Callable[..., str],
    position: Optional[tuple[int, int]] = None,
) -> None:
    """
    Send a rich song result (cover + caption + buttons) and save history.

    `position` = (index, total) when one clip held several songs: the card
    then starts with "🎵 2/3 · ⏱ 0:48" so the user knows where each one plays.
    """
    text = _("shazam_found", title=song.title, artist=song.artist)
    if position is not None and position[1] > 1:
        at = song.extra.get("at")
        header = f"🎵 {position[0]}/{position[1]}"
        if isinstance(at, (int, float)):
            header += f" · ⏱ {fmt_offset(at)}"
        text = f"{header}\n{text}"
    if song.album:
        text += f"\n💿 {song.album}"

    # Save to the user's history (best effort)
    try:
        async with AsyncSessionLocal() as session:
            await crud.add_history(
                session,
                user_id=user_id,
                title=song.title,
                artist=song.artist,
                source=source,
                links={
                    "spotify": song.spotify_url,
                    "youtube": song.youtube_url,
                    "shazam": song.shazam_url,
                },
            )
    except Exception:  # noqa: BLE001
        logger.exception("Failed to save shazam history")

    keyboard = await _links_keyboard(song, _)
    try:
        if song.image_url:
            await message.answer_photo(
                photo=song.image_url,
                caption=branded(text, _, "audio"),
                reply_markup=keyboard if keyboard.inline_keyboard else None,
            )
        else:
            await message.answer(
                text,
                reply_markup=keyboard if keyboard.inline_keyboard else None,
            )
    except (TelegramBadRequest, TelegramNotFound) as exc:
        # Bad cover URL / message too old → resend as plain text.
        logger.debug("Cover send failed, sending plain text: %s", exc)
        await safe_send(
            message,
            text,
            reply_markup=keyboard if keyboard.inline_keyboard else None,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Unexpected failure sending song result")
        await safe_send(
            message,
            text,
            reply_markup=keyboard if keyboard.inline_keyboard else None,
        )

    # Lyrics are now delivered by a background task (see recognize_media), so
    # they are intentionally NOT sent here to avoid duplicates.


# --------------------------------------------------------------------------- #
# Media-based recognition
# --------------------------------------------------------------------------- #
async def recognize_media(
    message: Message,
    kind: str,
    file_id: str,
    user_id: int,
    _: Callable[..., str],
) -> None:
    """
    Recognize a song from a media attachment and reply with the result.

    Shared by the message handler below and by the effects menu
    (`handlers.effects`), so both entry points behave identically.

    Args:
        message: message used to reply to the user.
        kind: one of voice / audio / video / video_note.
        file_id: Telegram file id of the media to recognize.
        user_id: real user id (for history); not `message.from_user` when
            called from a callback, where the message author is the bot.
        _: i18n translator.
    """
    status = await send_processing_message(message)
    path: Optional[Path] = None
    try:
        path = await _download_by_id(user_id, message.bot, file_id, kind)
        if _is_voice_query(message, kind):
            songs, spoken = await _recognize_or_transcribe(path, user_id)
            if not songs:
                await safe_delete(status)
                if spoken:
                    await _voice_search(message, spoken, _)
                else:
                    await message.answer(_("voice_not_understood"))
                return
        else:
            songs = await recognizer.recognize_all(path)
    except RecognitionError as exc:
        logger.info("Recognition failed: %s", exc.detail)
        await safe_delete(status)
        await message.answer(_(exc.key))
        return
    except TelegramBadRequest as exc:
        # "file is too big": the Bot API only downloads files up to 20 MB.
        logger.info("Recognition download refused: %s", exc)
        await safe_delete(status)
        await message.answer(_("shazam_file_too_big"))
        return
    except Exception:  # noqa: BLE001
        logger.exception("Shazam media handler error")
        await safe_delete(status)
        await message.answer(_("error_generic"))
        return
    finally:
        # Always remove the temporary file
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not delete %s", path, exc_info=True)

    await safe_delete(status)
    await reply_songs(message, songs, kind, user_id, _)


def _is_voice_query(message: Message, kind: str) -> bool:
    """A short voice note may be a spoken search ("Yulduz"), not a song."""
    if kind != "voice" or not speech.enabled():
        return False
    duration = getattr(message.voice, "duration", 0) or 0
    return duration <= speech.MAX_SECONDS


async def _recognize_or_transcribe(
    path: Path, user_id: int
) -> tuple[list[SongResult], Optional[str]]:
    """
    Shazam first; speech-to-text only when no song was found.

    A song always wins (the user held the phone to a speaker). Speech is a
    paid API, so it runs only for notes Shazam could not match (or when
    Shazam is rate-limited); the transcript then becomes a search.
    """
    try:
        return await recognizer.recognize_all(path), None
    except RecognitionError as exc:
        language = await resolve_language(user_id)
        try:
            spoken = await speech.transcribe(path, language)
        except Exception:  # noqa: BLE001 - speech is best effort
            logger.exception("Voice transcription failed")
            spoken = None
        if spoken:
            logger.info("Voice note is speech (%s): %r", exc.detail, spoken)
            return [], spoken
        if exc.key == "shazam_busy":
            raise
        return [], None


async def _voice_search(message: Message, spoken: str, _: Callable[..., str]) -> None:
    """Search YouTube for what the user said and show the usual result list."""
    from handlers.search import SearchFailed, search_songs, show_results  # avoid import cycle

    status = await message.answer(_("voice_searching", text=spoken), parse_mode=None)
    try:
        results = await search_songs(spoken)
    except SearchFailed:
        await safe_edit(status, _("search_error"))
        return
    await show_results(message, spoken, results, _, status=status, icon="🎤")


async def reply_songs(
    message: Message,
    songs: list[SongResult],
    source: str,
    user_id: int,
    _: Callable[..., str],
) -> None:
    """One card per song found (numbered when there is more than one)."""
    for index, song in enumerate(songs, start=1):
        await _reply_song(message, song, source, user_id, _, position=(index, len(songs)))


async def recognize_path(
    message: Message,
    path: Path,
    source: str,
    user_id: int,
    _: Callable[..., str],
    status: Optional[Message] = None,
) -> None:
    """
    Recognize a local media file and reply (used for links: the video was
    re-downloaded as audio). The caller owns `path` and deletes it.
    """
    try:
        songs = await recognizer.recognize_all(path)
    except RecognitionError as exc:
        logger.info("Recognition failed: %s", exc.detail)
        await safe_delete(status)
        await message.answer(_(exc.key))
        return
    await safe_delete(status)
    await reply_songs(message, songs, source, user_id, _)


# --------------------------------------------------------------------------- #
# Background scheduling (FIX 2)
# --------------------------------------------------------------------------- #
def schedule_recognition(
    message: Message,
    kind: str,
    file_id: str,
    user_id: int,
    _: Callable[..., str],
) -> None:
    """
    Run `recognize_media` as a background task (FIX 2).

    The update handler returns immediately; the download + Shazam round-trip
    happen off the event-loop update path. `user_download_gate` keeps one
    user from piling up parallel recognitions (FIX 7).
    """
    spawn(_recognition_background(message, kind, file_id, user_id, _))


async def _recognition_background(
    message: Message,
    kind: str,
    file_id: str,
    user_id: int,
    _: Callable[..., str],
) -> None:
    try:
        async with user_download_gate(user_id):
            await recognize_media(message, kind, file_id, user_id, _)
    except Exception:  # noqa: BLE001 - absolute safety net
        logger.exception("Background recognition failed")
        await message.answer(_("error_generic"))


@router.message(F.voice | F.video_note | F.audio | F.video)
async def handle_media_shazam(
    message: Message,
    _: Callable[..., str],
) -> None:
    """
    Recognize a song from a voice message, audio, video or video note.

    Note: the effects router is registered first, so audio / video / video
    notes are normally offered the effects menu; this handler still covers
    voice messages and works standalone if the registration order changes.
    """
    kind = (
        "voice"
        if message.voice
        else "video_note"
        if message.video_note
        else "audio"
        if message.audio
        else "video"
    )
    media = getattr(message, kind, None)
    if media is None:
        await message.answer(_("unsupported_content"))
        return
    # Heavy work goes to a background task (FIX 2).
    schedule_recognition(message, kind, media.file_id, user_id_of(message), _)


# --------------------------------------------------------------------------- #
# Button pressed while a recognition is pending (UX nicety)
# --------------------------------------------------------------------------- #
@router.callback_query(F.data == "shazam:hint")
async def shazam_hint(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Show the Shazam usage hint (used from the help menu)."""
    await callback.answer(_("shazam_hint"), show_alert=True)


# --------------------------------------------------------------------------- #
# Save to playlist (F12: Musiqa saqlash)
# --------------------------------------------------------------------------- #
@router.callback_query(F.data.startswith("sav:"))
async def handle_save_song(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Save the song from a result card to the user's playlist."""
    if not callback.data or not callback.message:
        await safe_answer(callback)
        return
    try:
        _prefix, token = callback.data.split(":", 1)
    except ValueError:
        await safe_answer(callback)
        return

    data = await cache_get(f"shzsav:{token}", as_json=True)
    if not isinstance(data, dict):
        await safe_answer(callback, _("shazam_not_found"), show_alert=True)
        return

    user_id = user_id_of_callback(callback)
    title = str(data.get("t") or "")
    artist = str(data.get("a") or "")
    if not title and not artist:
        await safe_answer(callback, _("shazam_not_found"), show_alert=True)
        return

    try:
        async with AsyncSessionLocal() as session:
            saved = await crud.save_song(
                session,
                user_id=user_id,
                title=title,
                artist=artist,
                spotify_url=str(data.get("sp") or None) or None,
                youtube_url=str(data.get("y") or None) or None,
                image_url=str(data.get("i") or None) or None,
            )
            total = await crud.count_saved_songs(session, user_id)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to save song")
        await safe_answer(callback, _("error_generic"), show_alert=True)
        return

    if saved is None:
        await safe_answer(callback, _("save_song_exists"), show_alert=True)
        return
    await safe_answer(callback, _("save_song_done", total=total))


__all__ = ["router", "recognizer", "recognize_media"]
