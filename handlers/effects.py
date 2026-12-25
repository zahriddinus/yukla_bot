"""
handlers/effects.py — audio / video effects (Slowed, Carrazeria, 8D Audio).

When the user sends an audio file, a video or a video note, the bot replies
with a small menu offering two actions:

    * Recognize song — hand the media to the Shazam recognizer
    * Apply effect   — open the effects keyboard:
        - Original     — send the media back unchanged
        - Slowed       — slow down by 15% (atempo=0.85)
        - Carrazeria   — hall / car reverb effect
        - 8D Audio     — rotating spatial audio effect

The chosen effect is produced with ffmpeg, which runs through
`asyncio.create_subprocess_exec` so the event loop is never blocked.

Because Telegram limits `callback_data` to 64 bytes, the media itself is not
embedded in the button. Instead a short random token is stored in memory and
mapped to the file_id + metadata; the file is downloaded from Telegram only
after the user picks an action.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from aiogram import F, Router
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import settings
from keyboards.main_menu import add_to_group_keyboard
from services.audio_tools import AUDIO_FILTERS, EFFECT_LABELS
from services.signature import with_signature
from services.task_manager import spawn, user_download_gate
from utils.telegram import (
    safe_delete,
    safe_edit,
    safe_edit_reply_markup,
    safe_send,
    send_processing_message,
    user_id_of_callback,
)

logger = logging.getLogger(__name__)

router: Router = Router(name="effects")

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #
MAX_PENDING = 100  # in-memory sessions kept before evicting the oldest

# Effect filters are shared with the audio-tools menu (services/audio_tools.py)
# so every effect sounds the same everywhere.
_AUDIO_FILTERS: dict[str, str] = AUDIO_FILTERS

# Effect action -> locale key used as the caption label.
_EFFECT_LABELS: dict[str, str] = {"orig": "effect_original", **EFFECT_LABELS}

# Effects that change playback speed: the video track must follow, otherwise
# picture and sound drift apart. Value = audio speed factor.
_SPEED_FACTORS: dict[str, float] = {"slow": 0.88, "slowrev": 0.88}

# Pending media sessions: {token: {"file_id", "kind", "title", "performer"}}
_pending: dict[str, dict[str, Any]] = {}

def _ffmpeg_exe() -> str:
    """
    Resolve the ffmpeg executable path.

    Uses `settings.ffmpeg_location` when it is set (either a folder that
    contains the binary or a full path to it). When empty — or when the
    configured path does not exist (e.g. a Windows path left in `.env` on a
    Linux server) — falls back to "ffmpeg" and lets the OS resolve it from
    PATH.
    """
    location = settings.ffmpeg_location
    if not location:
        return "ffmpeg"
    path = Path(location)
    candidate = (
        path / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if path.is_dir()
        else path
    )
    return str(candidate) if candidate.exists() else "ffmpeg"

def _cache_token(token: str, data: dict[str, Any]) -> None:
    """Store a pending media session, evicting the oldest one when full."""
    if len(_pending) >= MAX_PENDING:
        oldest = next(iter(_pending))
        _pending.pop(oldest, None)
    _pending[token] = data

def _choice_keyboard(
    token: str, _: Callable[..., str], is_video: bool = False
) -> InlineKeyboardMarkup:
    """Build the top-level menu (recognize / apply effect) for a token."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=_("fx_recognize"), callback_data=f"fx:song:{token}"
            ),
        ],
        [
            InlineKeyboardButton(
                text=_("fx_apply"), callback_data=f"fx:menu:{token}"
            ),
        ],
    ]
    if is_video:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_("fx_shot"), callback_data=f"fx:shot:{token}"
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=_("cancel"), callback_data=f"fx:cancel:{token}"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)

def _effects_keyboard(token: str, _: Callable[..., str]) -> InlineKeyboardMarkup:
    """Build the effects inline keyboard for a pending media token."""

    def btn(label_key: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=_(label_key), callback_data=f"fx:{action}:{token}")

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("effect_original", "orig")],
            [btn("effect_slowed", "slow"), btn("effect_slowed_reverb", "slowrev")],
            [btn("effect_8d", "8d"), btn("effect_carrazeria", "carr")],
            [btn("cancel", "cancel")],
        ]
    )

async def _run_ffmpeg(args: list[str], timeout: int = 600) -> tuple[int, str]:
    """
    Run an ffmpeg command asynchronously.

    Args:
        args: full command line, args[0] is the ffmpeg executable.
        timeout: maximum seconds to wait before killing the process.

    Returns:
        (return_code, stderr_text)
    """
    logger.debug("ffmpeg %s", " ".join(args))
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return 1, "ffmpeg timed out"
    return process.returncode or 0, stderr.decode(errors="ignore")

async def _apply_effect(source: Path, action: str, is_video: bool) -> Path:
    """
    Apply an audio effect to `source` with ffmpeg.

    Audio input -> MP3 output. Video input -> MP4 output where the video
    track is either slowed together with the audio (Slowed) or copied
    unchanged while only the audio is filtered (Carrazeria / 8D).

    Args:
        source: downloaded input file.
        action: a key of AUDIO_FILTERS (slow, slowrev, 8d, carr).
        is_video: True when the input has a video track.

    Returns:
        Path to the produced file.

    Raises:
        RuntimeError: when ffmpeg fails to produce the output.
    """
    exe = _ffmpeg_exe()

    if is_video:
        dest = source.with_suffix(".out.mp4")
        speed = _SPEED_FACTORS.get(action)
        if speed:
            # Speed-changing effect: retime the video to match the audio.
            args = [
                exe,
                "-y",
                "-i",
                str(source),
                "-filter_complex",
                f"[0:v]setpts={1 / speed:.4f}*PTS[v];[0:a]{_AUDIO_FILTERS[action]}[a]",
                "-map",
                "[v]",
                "-map",
                "[a]",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(dest),
            ]
        else:
            # Keep the video track as-is, filter only the audio.
            args = [
                exe,
                "-y",
                "-i",
                str(source),
                "-map",
                "0:v",
                "-c:v",
                "copy",
                "-af",
                _AUDIO_FILTERS[action],
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(dest),
            ]
    else:
        dest = source.with_suffix(".out.mp3")
        args = [
            exe,
            "-y",
            "-i",
            str(source),
            "-filter:a",
            _AUDIO_FILTERS[action],
            "-vn",
            "-acodec",
            "libmp3lame",
            "-q:a",
            "2",
            str(dest),
        ]

    code, err = await _run_ffmpeg(args)
    if code != 0 or not dest.exists():
        raise RuntimeError(f"ffmpeg effect failed: {err[-400:]}")
    return dest

async def _take_screenshot(source: Path) -> Path:
    """
    Extract the first frame of a video as a JPEG screenshot.

    Args:
        source: downloaded input video file.

    Returns:
        Path to the produced JPEG (source.with_suffix(".shot.jpg")).

    Raises:
        RuntimeError: when ffmpeg fails to produce the image.
    """
    dest = source.with_suffix(".shot.jpg")
    args = [
        _ffmpeg_exe(),
        "-y",
        "-i",
        str(source),
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(dest),
    ]
    code, err = await _run_ffmpeg(args)
    if code != 0 or not dest.exists():
        raise RuntimeError(f"ffmpeg screenshot failed: {err[-400:]}")
    return dest

async def _send_screenshot(
    message: Message,
    path: Path,
    _: Callable[..., str],
    caption: str = "",
) -> None:
    """Send the produced screenshot as a photo with a signature."""
    file = FSInputFile(path, filename="screenshot.jpg")
    signed = with_signature(caption[:1024], _, "photo")
    await message.answer_photo(
        photo=file,
        caption=signed if signed else None,
        reply_markup=add_to_group_keyboard(),
    )

async def _download_media(message: Message, file_id: str, kind: str) -> Path:
    """Download a Telegram media file by file_id into the downloads folder."""
    suffix = {"audio": ".mp3", "video": ".mp4", "video_note": ".mp4"}.get(
        kind, ".bin"
    )
    path = (
        settings.download_path
        / f"fx_{message.chat.id}_{uuid.uuid4().hex[:10]}{suffix}"
    )
    file = await message.bot.get_file(file_id)
    await message.bot.download(file, destination=path)
    return path

async def _send_result(
    message: Message,
    path: Path,
    session: dict[str, Any],
    is_video: bool,
    action: str,
    _: Callable[..., str],
) -> None:
    """Send the produced media back as audio (or video) with a caption."""
    file = FSInputFile(path, filename=path.name)
    label = _(_EFFECT_LABELS.get(action, "effect_original"))
    caption = f"{label}\n{session.get('title') or ''}".strip()[:1024]
    signed = with_signature(caption, _, "video" if is_video else "audio")
    markup = add_to_group_keyboard()

    if is_video:
        await message.answer_video(
            video=file,
            caption=signed,
            supports_streaming=True,
            reply_markup=markup,
        )
    else:
        # Telegram limits title / performer to 64 characters.
        title = (session.get("title") or "Audio")[:64]
        performer = (session.get("performer") or "")[:64] or None
        # Duration for the player (ffprobe on the produced file).
        try:
            from services.audio_utils import get_duration

            dur = int(await get_duration(path))
        except Exception:  # noqa: BLE001 - duration is best-effort
            dur = 0
        await message.answer_audio(
            audio=file,
            title=title,
            performer=performer,
            duration=dur or None,
            caption=signed,
            reply_markup=markup,
        )

# --------------------------------------------------------------------------- #
# Media received -> offer the action menu (recognize / apply effect)
# --------------------------------------------------------------------------- #
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024
_AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac", ".wma", ".amr"}
_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".3gp", ".m4v", ".wmv", ".flv"}


def document_media_kind(doc: Any) -> Optional[str]:
    """
    "audio" / "video" for a media file sent as a document, else None.

    Users often send songs and clips "as a file" (no compression), which
    Telegram delivers as a document. The MIME type decides; the file name
    extension covers clients that send application/octet-stream. Other
    documents (PDF, ZIP...) are ignored silently, as before (groups!).
    """
    if doc is None:
        return None
    mime = (doc.mime_type or "").lower()
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    suffix = Path(doc.file_name or "").suffix.lower()
    if suffix in _AUDIO_EXTS:
        return "audio"
    if suffix in _VIDEO_EXTS:
        return "video"
    return None


@router.message(F.audio | F.video | F.video_note | F.document.func(document_media_kind))
async def handle_effect_media(message: Message, _: Callable[..., str]) -> None:
    """
    Offer the action menu when the user sends audio / video / video note,
    or one of those as a file (document).

    The menu lets the user either recognize the song (Shazam) or apply an
    effect. Only lightweight metadata is stored; the media is downloaded
    later, once the user picks an action.
    """
    doc_kind = document_media_kind(message.document)
    if doc_kind is not None:
        kind = doc_kind
        media = message.document
        name = media.file_name or ("Audio" if kind == "audio" else "Video")
        title = Path(name).stem if kind == "audio" else name
        performer = ""
    elif message.audio:
        kind = "audio"
        media = message.audio
        title = media.title or media.file_name or "Audio"
        performer = media.performer or ""
    elif message.video:
        kind = "video"
        media = message.video
        title = media.file_name or "Video"
        performer = ""
    else:
        kind = "video_note"
        media = message.video_note
        title = "Video note"
        performer = ""

    # The Bot API only downloads files up to 20 MB: say so now instead of
    # offering a menu whose every action would fail.
    if (getattr(media, "file_size", 0) or 0) > TELEGRAM_DOWNLOAD_LIMIT:
        await safe_send(message, _("shazam_file_too_big"))
        return

    token = uuid.uuid4().hex[:16]
    _cache_token(
        token,
        {
            "file_id": media.file_id,
            "kind": kind,
            "title": title,
            "performer": performer,
        },
    )

    await safe_send(
        message,
        _("fx_menu_title"),
        reply_markup=_choice_keyboard(
            token, _, is_video=kind in {"video", "video_note"}
        ),
    )

# --------------------------------------------------------------------------- #
# Callback dispatch: recognize / open effects / apply effect / cancel
# --------------------------------------------------------------------------- #
@router.callback_query(F.data.startswith("fx:"))
async def handle_effect_choice(
    callback: CallbackQuery, _: Callable[..., str]
) -> None:
    """
    Handle all `fx:` callbacks for a pending media session.

    Actions:
        song   — run Shazam recognition on the media
        menu   — reveal the effects keyboard
        orig / slow / carr / 8d — produce and send the chosen effect
        cancel — drop the session and remove the keyboard
    """
    # Answer IMMEDIATELY so the callback never expires while the (possibly
    # slow) download / ffmpeg work runs below. A callback can only be
    # answered once, so this is the ONLY callback.answer() call in this
    # handler.
    await callback.answer()

    if not callback.data or not callback.message:
        return

    try:
        _prefix, action, token = callback.data.split(":", 2)
    except ValueError:
        return

    # Removed effects (e.g. Bass Boost) on old menus: say so instead of failing.
    if action not in {"song", "menu", "cancel", "orig", "shot"} and action not in _AUDIO_FILTERS:
        await callback.message.answer(_("button_removed"))
        return

    session = _pending.get(token)
    if not session:
        await callback.message.answer(_("session_expired"))
        return

    # Cancel drops the session and removes the keyboard.
    if action == "cancel":
        _pending.pop(token, None)
        await safe_edit_reply_markup(callback.message, reply_markup=None)
        return

    # "Apply effect" -> reveal the effects keyboard (same pending session).
    if action == "menu":
        await safe_edit(
            callback.message,
            _("effects_title"),
            reply_markup=_effects_keyboard(token, _),
        )
        return

    # "Recognize song" -> hand the pending media over to the Shazam handler.
    if action == "song":
        _pending.pop(token, None)
        await safe_edit_reply_markup(callback.message, reply_markup=None)
        # Local import: keeps the handlers package free of import cycles.
        from handlers import shazam as shazam_module

        # Run Shazam in the background (FIX 2).
        shazam_module.schedule_recognition(
            callback.message,
            session["kind"],
            session["file_id"],
            user_id_of_callback(callback),
            _,
        )
        return

    # Remove the keyboard so a request cannot be fired twice.
    await safe_edit_reply_markup(callback.message, reply_markup=None)

    # FIX 4: consume the session atomically BEFORE the heavy work. Popping
    # here (same pattern as the `song` branch) means a double-tap can never
    # queue the same effect twice — the second pop returns None and bails.
    session = _pending.pop(token, None)
    if session is None:
        return

    # The download + ffmpeg work is heavy: run it in the background (FIX 2)
    # so this callback returns immediately.
    spawn(
        _effect_background(
            callback.message, session, action, user_id_of_callback(callback), _
        )
    )


async def _effect_background(
    message: Message,
    session: dict[str, Any],
    action: str,
    user_id: int,
    _: Callable[..., str],
) -> None:
    """Background worker that produces and sends an effect (FIX 2)."""
    status = await send_processing_message(message)

    source: Optional[Path] = None
    produced: Optional[Path] = None
    try:
        async with user_download_gate(user_id):
            source = await _download_media(
                message, session["file_id"], session["kind"]
            )
            is_video = session["kind"] in {"video", "video_note"}

            if action == "shot":
                produced = await _take_screenshot(source)
                await _send_screenshot(message, produced, _, caption=session.get("title") or "")
                await safe_delete(status)
                return

            if action == "orig":
                produced = source
            else:
                produced = await _apply_effect(source, action, is_video)

            await _send_result(message, produced, session, is_video, action, _)

            await safe_delete(status)
    except Exception:  # noqa: BLE001 - never crash on a bad media file
        logger.exception("Effect %s failed", action)
        await safe_delete(status)
        await message.answer(_("error_generic"))
    finally:
        # Always remove the temporary files (set avoids double delete).
        for temp in {source, produced}:
            if temp is None:
                continue
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not delete %s", temp, exc_info=True)


__all__ = ["router"]