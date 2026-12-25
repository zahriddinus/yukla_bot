"""
handlers/download.py — media download from a URL.

User sends a link -> bot detects the platform -> downloads with yt-dlp
-> sends the file back -> saves the record to the download history.
"""

from __future__ import annotations

import asyncio
import html
import re
import logging
import time
import uuid
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlsplit

from aiogram import F, Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
)
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

import aiohttp
import yt_dlp

from config import settings
from database import AsyncSessionLocal
from database import crud
from keyboards.main_menu import add_to_group_keyboard
from services.cache import cache_pop, cache_set
from services.cleanup import FileLease
from services.downloader import (
    VIDEO_QUALITIES,
    DownloadError,
    DownloadResult,
    Downloader,
    detect_platform,
    is_url,
)
from services.audio_tools import cached_token as _cached_fx_token
from services.audio_tools import token_for_file as _fx_token_for
from services import tiktok_fallback
from services.signature import bot_name, branded, with_signature
from services.task_manager import check_rate_limit, spawn, user_download_gate
from utils.telegram import (
    safe_delete,
    safe_edit,
    safe_edit_reply_markup,
    safe_send,
    send_processing_message,
    user_id_of,
    user_id_of_callback,
)
from utils.url_utils import extract_youtube_video_id as _extract_video_id

logger = logging.getLogger(__name__)

router: Router = Router(name="download")

downloader = Downloader()

_TITLE_CACHE: dict[str, tuple[float, str]] = {}
_TITLE_TTL = 60.0
_YT_TITLE_TIMEOUT = 5.0  # plain request takes ~3 s; 3.0 timed out almost always
_TOKEN_TTL = 600

# Per-item download timeouts (seconds). Generous: YouTube/Instagram merges on a
# slow server can take well over 25 s.
_DOWNLOAD_TIMEOUT = 90.0
_BULK_TIMEOUT = 120.0

_SEND_TIMEOUT = 300
_SEND_RETRIES = 2
_SEND_RETRY_DELAY = 2.0

def _bot_name() -> str:
    """Bot username for captions / deep links (no leading @)."""
    return bot_name()


def _caption(_: Callable[..., str], key: str) -> str:
    """Localized "@bot orqali ..." caption (caption_audio / _video / _document)."""
    return branded("", _, {"caption_video": "video", "caption_document": "document"}.get(key, "audio"))


def _group_button(_: Callable[..., str]) -> InlineKeyboardButton:
    """The shared "add the bot to a group" URL button."""
    return InlineKeyboardButton(
        text=_("btn_add_group"),
        url=f"https://t.me/{_bot_name()}?startgroup=true",
    )


def _video_keyboard(
    _: Callable[..., str], ref_id: Optional[int] = None
) -> InlineKeyboardMarkup:
    """Keyboard for videos: "🎧 Get the audio" (if ref_id), find songs, Add-to-group."""
    rows: list[list[InlineKeyboardButton]] = []
    if ref_id:
        rows.append([InlineKeyboardButton(text=_("btn_get_audio"), callback_data=f"sw:a:{ref_id}")])
    rows.append([InlineKeyboardButton(text=_("fx_recognize"), callback_data=f"rc:{ref_id or 0}")])
    rows.append([_group_button(_)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _audio_keyboard(
    _: Callable[..., str], token: str | None = None, ref_id: Optional[int] = None
) -> InlineKeyboardMarkup:
    """Audio keyboard: like, effects (token), "🎬 Get the video" (ref_id), Add-to-group."""
    # ❤️/💔 and 🎛 Effektlar share the first row.
    first_row = [InlineKeyboardButton(text="❤️/💔", callback_data="audio_like")]
    if token:
        first_row.append(
            InlineKeyboardButton(text=_("btn_fx_menu"), callback_data=f"at:m:{token}")
        )
    rows = [first_row]
    if ref_id:
        rows.append([InlineKeyboardButton(text=_("btn_get_video"), callback_data=f"sw:v:{ref_id}")])
    rows.append([_group_button(_)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "audio_like")
async def handle_audio_like(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """
    ❤️/💔 — toggle the audio in the user's playlist (/my).

    Title / performer come from the audio message itself, so no extra state
    is needed in the button.
    """
    audio = callback.message.audio if callback.message else None
    if audio is None:
        await callback.answer(_("error_generic"), show_alert=True)
        return
    title = (audio.title or audio.file_name or "").strip()
    artist = (audio.performer or "").strip()
    if not title and not artist:
        await callback.answer(_("error_generic"), show_alert=True)
        return

    user_id = callback.from_user.id
    try:
        async with AsyncSessionLocal() as session:
            if await crud.is_song_saved(session, user_id, title, artist):
                await crud.delete_saved_song(session, user_id, title, artist)
                await callback.answer(_("playlist_removed"))
                return
            await crud.save_song(session, user_id=user_id, title=title, artist=artist)
            total = await crud.count_saved_songs(session, user_id)
    except Exception:  # noqa: BLE001
        logger.exception("Playlist toggle failed for %s", user_id)
        await callback.answer(_("error_generic"), show_alert=True)
        return
    await callback.answer(_("save_song_done", total=total))


@router.callback_query(F.data.in_({"save_video", "audio_grid"}))
async def handle_legacy_buttons(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Buttons removed from the UI; old messages may still carry them."""
    await callback.answer(_("button_removed"))


async def _send_with_retry(factory: Callable[[], object]) -> Message | None:
    last_exc: Optional[BaseException] = None
    for attempt in range(_SEND_RETRIES + 1):
        try:
            return await factory()
        except TelegramNetworkError as exc:
            last_exc = exc
            if attempt >= _SEND_RETRIES:
                raise
            logger.warning(
                "Media upload network error (attempt %d/%d): %s",
                attempt + 1, _SEND_RETRIES + 1, exc,
            )
            await asyncio.sleep(_SEND_RETRY_DELAY)
    if last_exc is not None:
        raise last_exc
    return None


async def _set_choice(url: str, title: str, platform: str = "youtube") -> str:
    token = uuid.uuid4().hex[:16]
    await cache_set(f"yt_choice:{token}", (url, title, platform), ttl=_TOKEN_TTL)
    return token


async def _pop_choice(token: str) -> Optional[tuple[str, str, str]]:
    """(url, title, platform). Old 2-item tokens (e.g. from Shazam) are YouTube."""
    entry = await cache_pop(f"yt_choice:{token}")
    if not entry or len(entry) not in (2, 3):
        return None
    platform = str(entry[2]) if len(entry) == 3 else "youtube"
    return str(entry[0]), str(entry[1]), platform


CHOICE_PLATFORMS = {"youtube"}

# Instagram post kinds that can carry a video (reels, IGTV, feed posts).
# Stories / highlights have their own handler above.
_INSTAGRAM_MEDIA_PATHS = ("/reel/", "/reels/", "/p/", "/tv/")


def _is_instagram_media(url: str) -> bool:
    lowered = (url or "").lower()
    return ("instagram.com/" in lowered or "instagr.am/" in lowered) and any(
        p in lowered for p in _INSTAGRAM_MEDIA_PATHS
    )

_SCHEME_TYPOS: tuple[tuple[str, str], ...] = (
    ("ttps://", "https://"),
    ("ttps:/", "https://"),
    ("htps://", "https://"),
    ("htp://", "http://"),
    ("htp:/", "http://"),
    ("http:/", "http://"),
    ("https:/", "https://"),
)


def _fix_url_scheme(url: str) -> str:
    if not url:
        return url
    low = url.lower()
    if low.startswith(("http://", "https://")):
        return url
    for bad, good in _SCHEME_TYPOS:
        if low.startswith(bad):
            fixed = good + url[len(bad):]
            logger.info("Fixed URL scheme typo: %r → %r", url[:20], fixed[:20])
            return fixed
    if low.startswith("www."):
        fixed = "https://" + url
        logger.info("Prepended scheme to URL: %r", url[:20])
        return fixed
    return url


def _extract_url(message: Message) -> Optional[str]:
    text = message.text or message.caption or ""
    if not text:
        return None

    if message.entities:
        for entity in message.entities:
            if entity.type in {"url", "text_link"}:
                if entity.type == "text_link":
                    return _fix_url_scheme(entity.url)
                return _fix_url_scheme(text[entity.offset : entity.offset + entity.length])

    for token in text.split():
        if is_url(token):
            return _fix_url_scheme(token)
    return None


def _youtube_oembed_title(url: str, timeout: float = 4.0) -> str:
    """Blocking: a video's title from YouTube's public oEmbed endpoint ('' on failure)."""
    import json
    import urllib.parse
    import urllib.request

    vid = _extract_video_id(url)
    if not vid:
        return ""
    api = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
        f"https://www.youtube.com/watch?v={vid}", safe=""
    )
    try:
        req = urllib.request.Request(api, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return str(json.load(resp).get("title") or "").strip()
    except Exception:  # noqa: BLE001 - 401/404 for private videos, network errors
        return ""


def _fetch_youtube_title(url: str) -> str:
    now = time.monotonic()
    cached = _TITLE_CACHE.get(url)
    if cached is not None and now - cached[0] < _TITLE_TTL:
        return cached[1]

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "noplaylist": True,
        "socket_timeout": 10,
        "retries": 1,
        "extractor_retries": 1,
    }
    if settings.youtube_proxy:
        ydl_opts["proxy"] = settings.youtube_proxy

    # oEmbed first: ~0.05 s, not affected by YouTube's bot check, no proxy
    # needed. yt-dlp (1-3 s direct, ~15 s through WARP) only as a fallback,
    # e.g. for videos oEmbed refuses (private / age-restricted).
    raw = _youtube_oembed_title(url)
    if not raw:
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                raw = (info.get("title") or "").strip()
        except Exception:
            return ""
    title = raw.rstrip(" |·-—•").strip()

    _TITLE_CACHE[url] = (now, title)
    if len(_TITLE_CACHE) > 256:
        oldest = min(_TITLE_CACHE, key=lambda k: _TITLE_CACHE[k][0])
        _TITLE_CACHE.pop(oldest, None)
    return title


def _youtube_thumbnails(url: str) -> list[str]:
    vid = _extract_video_id(url)
    if not vid:
        return []
    return [
        f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg",
        f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
    ]


def _is_instagram_story(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return "instagram.com/stories/" in lowered or "instagr.am/stories/" in lowered


def _is_instagram_highlights(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return (
        "instagram.com/stories/highlights/" in lowered
        or "instagr.am/stories/highlights/" in lowered
    )


_BULK_MAX = 10


def _is_youtube_collection(url: str) -> bool:
    if not url:
        return False
    lowered = url.lower()
    if "youtube.com/playlist" in lowered or "music.youtube.com/playlist" in lowered:
        return True
    try:
        parts = urlsplit(url)
        path = parts.path.lower()
        if path.startswith(("/@", "/channel/", "/c/", "/user/", "/feeds")):
            return True
        netloc = parts.netloc.lower()
        if "youtube.com" in netloc or netloc.endswith("youtu.be") or netloc == "youtu.be":
            query = parse_qs(parts.query)
            if query.get("list") and not query.get("v"):
                return True
    except Exception:
        return False
    return False


async def _link_ref(url: str, platform: str, title: Optional[str] = None) -> Optional[int]:
    """DB id for the audio <-> video switch button (None if the DB is unavailable)."""
    try:
        async with AsyncSessionLocal() as session:
            return await crud.get_or_create_link_ref(session, url, platform, title)
    except Exception:  # noqa: BLE001 - the switch button is optional
        logger.debug("link ref failed for %s", url, exc_info=True)
        return None


async def _send_file(
    message: Message,
    path: Path,
    content_type: str,
    caption: str,
    _: Callable[..., str],
    title: str = "",
    performer: str = "",
    duration: int = 0,
    thumbnail: Optional[Path] = None,
    ref_id: Optional[int] = None,
) -> Optional[Message]:
    file = FSInputFile(path, filename=path.name)
    signed = with_signature(caption, _, "photo")
    markup = add_to_group_keyboard()
    thumb_file = FSInputFile(thumbnail) if thumbnail else None

    with FileLease([path]):
        try:
            if content_type == "video":
                try:
                    return await _send_with_retry(
                        lambda: message.answer_video(
                            video=file,
                            caption=_caption(_, "caption_video"),
                            thumbnail=thumb_file,
                            reply_markup=_video_keyboard(_, ref_id),
                            request_timeout=_SEND_TIMEOUT,
                        )
                    )
                except (TelegramBadRequest, TelegramNotFound):
                    file = FSInputFile(path, filename=path.name)
                    return await _send_with_retry(
                        lambda: message.answer_document(
                            document=file,
                            caption=_caption(_, "caption_document"),
                            reply_markup=markup,
                            request_timeout=_SEND_TIMEOUT,
                        )
                    )
            elif content_type == "audio":
                fx_token = _fx_token_for(path.name)
                dur = int(duration or 0)
                if dur <= 0:
                    try:
                        from services.audio_utils import get_duration
                        dur = int(await get_duration(path))
                    except Exception:
                        dur = 0
                audio_title = (title or "").rstrip(" |·-—•").strip()
                for prefix in ("Video, ", "Video ", "VIDEO, ", "VIDEO "):
                    if audio_title.startswith(prefix):
                        audio_title = audio_title[len(prefix):].strip()
                        break
                return await _send_with_retry(
                    lambda: message.answer_audio(
                        audio=file,
                        title=audio_title[:64] or None,
                        performer=(performer or "")[:64] or None,
                        duration=dur or None,
                        thumbnail=thumb_file,
                        caption=_caption(_, "caption_audio"),
                        reply_markup=_audio_keyboard(_, fx_token, ref_id),
                        request_timeout=_SEND_TIMEOUT,
                    )
                )
            elif content_type == "image":
                return await _send_with_retry(
                    lambda: message.answer_photo(
                        photo=file,
                        caption=signed,
                        reply_markup=markup,
                        request_timeout=_SEND_TIMEOUT,
                    )
                )
            else:
                return await _send_with_retry(
                    lambda: message.answer_document(
                        document=file,
                        caption=_caption(_, "caption_document"),
                        reply_markup=markup,
                        request_timeout=_SEND_TIMEOUT,
                    )
                )
        except (TelegramBadRequest, TelegramNotFound) as exc:
            if "too big" in str(exc).lower() or "failed" in str(exc).lower():
                raise DownloadError("file_too_large", str(exc)) from exc
            logger.warning("Cannot send %s: %s", path.name, exc)
            raise DownloadError("download_failed", str(exc)) from exc
        except TelegramForbiddenError as exc:
            # In a private chat the chat id IS the user id — reliable even when
            # `message` is the bot's own message (callback flows).
            uid = (
                message.chat.id
                if message.chat and message.chat.type == "private"
                else user_id_of(message)
            )
            if uid and not (message.from_user and message.from_user.is_bot and uid == message.from_user.id):
                async with AsyncSessionLocal() as session:
                    await crud.set_user_blocked(session, uid)
            logger.warning("User %s blocked the bot", uid)
            raise DownloadError("download_failed", str(exc)) from exc
        except TelegramNetworkError as exc:
            logger.warning("Media upload gave up after retries: %s", exc)
            raise DownloadError("download_failed", str(exc)) from exc


async def _choice_keyboard(
    url: str, title: str, _: Callable[..., str], platform: str = "youtube"
) -> InlineKeyboardMarkup:
    token = await _set_choice(url, title, platform)
    if platform == "youtube":
        # Quality picker: each button = the best quality at or below it that
        # fits Telegram's 50 MB (services.downloader.quality_format).
        def q(label: str, quality: str) -> InlineKeyboardButton:
            return InlineKeyboardButton(text=label, callback_data=f"ytq:{quality}:{token}")

        return InlineKeyboardMarkup(
            inline_keyboard=[
                [q("🎬 240p", "240"), q("🎬 360p", "360"), q("🎬 480p", "480")],
                [q("🎬 720p", "720"), q(_("quality_best"), "best")],
                [InlineKeyboardButton(text="🎧 Audio", callback_data=f"yta:{token}")],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎬 Video", callback_data=f"ytv:{token}"),
                InlineKeyboardButton(text="🎧 Audio", callback_data=f"yta:{token}"),
            ]
        ]
    )


def _user_id_from(message: Message) -> int:
    return user_id_of(message)


def _schedule_download(
    message: Message,
    _: Callable[..., str],
    url: str,
    platform: str,
    *,
    as_audio: bool = False,
    status: Message,
    title_hint: Optional[str] = None,
    user_id: Optional[int] = None,
    quality: Optional[str] = None,
) -> None:
    # Callback flows pass the clicking user explicitly: `message` is then the
    # bot's own message and its from_user is the BOT, not the user.
    if not user_id:
        user_id = _user_id_from(message)

    if not check_rate_limit(user_id):
        spawn(_reject_rate_limited(status, _))
        return

    spawn(
        _download_background(
            message, _, url, platform,
            as_audio=as_audio, status=status,
            title_hint=title_hint, user_id=user_id, quality=quality,
        )
    )


async def _reject_rate_limited(status: Message, _: Callable[..., str]) -> None:
    await safe_delete(status)
    await safe_send(status, _("too_many_downloads"))


async def _download_background(
    message: Message,
    _: Callable[..., str],
    url: str,
    platform: str,
    *,
    as_audio: bool,
    status: Message,
    title_hint: Optional[str],
    user_id: int,
    quality: Optional[str] = None,
) -> None:
    try:
        async with user_download_gate(user_id):
            await _perform_download(
                message, _, url, platform, as_audio, status, title_hint,
                user_id=user_id, quality=quality,
            )
    except TelegramForbiddenError:
        logger.info("Background task aborted: user %s blocked the bot", user_id)
        try:
            async with AsyncSessionLocal() as session:
                await crud.set_user_blocked(session, user_id, True)
        except Exception:
            logger.debug("Could not mark user %s blocked", user_id, exc_info=True)
        await safe_delete(status)
    except TelegramNetworkError as exc:
        logger.warning("Background task: network error for %s: %s", url, exc)
        await safe_delete(status)
        await safe_send(message, _("error_generic"))
    except (TelegramBadRequest, TelegramNotFound):
        logger.warning("Background task: TelegramBadRequest for %s", url)
        await safe_delete(status)
    except Exception:
        logger.exception("Background download failed for %s", url)
        if not await safe_edit(status, _("error_generic")):
            await safe_send(message, _("error_generic"))
        await safe_delete(status)


@router.message(F.text.func(_is_instagram_story))
async def handle_instagram_story(message: Message, _: Callable[..., str]) -> None:
    url = _extract_url(message)
    if not url:
        await message.answer(_("only_url_or_media"))
        return
    if not url.lower().startswith(("http://", "https://")):
        logger.info("Rejected malformed URL: %r", url[:60])
        await message.answer(_("invalid_link"))
        return

    if _is_instagram_highlights(url):
        logger.info(
            "Instagram Highlights request from %s: %s",
            _user_id_from(message), url,
        )
        status = await send_processing_message(message)
        spawn(_highlights_probe_background(message, _, url, status))
        return

    logger.info(
        "Instagram Story request from %s: %s", _user_id_from(message), url
    )

    status = await send_processing_message(message)

    _schedule_download(
        message, _, url, platform="instagram", as_audio=False, status=status
    )


async def _highlights_probe_background(
    message: Message, _: Callable[..., str], url: str, status: Message
) -> None:
    try:
        _title, items, is_collection = await downloader.list_entries(
            url, platform="instagram", max_items=_BULK_MAX
        )
    except DownloadError as exc:
        logger.warning("Highlights probe failed (%s): %s", exc.key, exc.detail)
        await safe_delete(status)
        await safe_send(message, _error_text(_, exc, files=None))
        return
    except Exception:
        logger.exception("Unexpected Highlights probe error for %s", url)
        await safe_delete(status)
        await safe_send(message, _("download_failed"))
        return

    await safe_delete(status)

    if not is_collection or len(items) < 2:
        single_url = items[0][0] if items else url
        new_status = await send_processing_message(message)
        _schedule_download(
            message, _, single_url, "instagram", as_audio=False, status=new_status
        )
        return

    logger.info("Highlights for %s: %d entries", url, len(items))
    spawn(_multi_download_background(message, _, items, "instagram", as_audio=False))


@router.message(F.text.func(lambda text: bool(text) and is_url(text)))
async def handle_link(message: Message, _: Callable[..., str]) -> None:
    url = _extract_url(message)
    if not url:
        await message.answer(_("only_url_or_media"))
        return
    if not url.lower().startswith(("http://", "https://")):
        logger.info("Rejected malformed URL: %r", url[:60])
        await message.answer(_("invalid_link"))
        return

    platform = detect_platform(url)
    logger.info(
        "Download request from %s: %s (%s)",
        _user_id_from(message), url, platform,
    )

    if platform == "other":
        await message.answer(_("platform_not_supported"))
        return

    if platform == "youtube" and _is_youtube_collection(url):
        await _start_youtube_bulk(message, _, url)
        return

    status = await send_processing_message(message)

    # Instagram / TikTok videos get the same preview + Video / Audio choice
    # as YouTube (photo posts and slideshows are still downloaded directly).
    if platform in PREVIEW_PLATFORMS and (
        platform != "instagram" or _is_instagram_media(url)
    ):
        spawn(_media_preview_background(message, _, url, platform, status))
        return

    if platform in CHOICE_PLATFORMS:
        # Start the slow YouTube extraction (~6 s) now, in the background:
        # by the time the user taps Video / Audio it is (nearly) done.
        downloader.prefetch(url)
        try:
            title = await asyncio.wait_for(
                asyncio.to_thread(_fetch_youtube_title, url),
                timeout=_YT_TITLE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.warning("YouTube title fetch timed out for %s", url)
            title = ""
        except Exception:
            logger.exception("YouTube metadata fetch failed for %s", url)
            title = ""

        await safe_delete(status)

        await _send_youtube_preview(message, _, url, title)
        return

    _schedule_download(
        message, _, url, platform, as_audio=False, status=status
    )


async def _send_youtube_preview(
    message: Message, _: Callable[..., str], url: str, title: str
) -> None:
    await _send_choice_preview(message, _, url, title, "youtube", _youtube_thumbnails(url))


async def _fetch_image(url: str) -> Optional[bytes]:
    """Download a thumbnail ourselves (Telegram cannot fetch some CDN URLs)."""
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers={"User-Agent": "Mozilla/5.0"}) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
                return data if 0 < len(data) <= 5 * 1024 * 1024 else None
    except Exception:  # noqa: BLE001 - a missing preview is not an error
        return None


async def _send_choice_preview(
    message: Message,
    _: Callable[..., str],
    url: str,
    title: str,
    platform: str,
    thumbnails: list[str],
    subtitle: str = "",
) -> None:
    """Cover + title + "🎬 Video / 🎧 Audio" buttons (YouTube, Instagram)."""
    icon = {"instagram": "📸", "tiktok": "🎵"}.get(platform, "🎬")
    fallback = _(f"{platform}_link_detected" if platform in PREVIEW_PLATFORMS else "youtube_link_detected")
    header = f"{icon} {html.escape(title)}" if title else fallback
    text = f"<b>{header}</b>\n"
    if subtitle:
        text += f"{html.escape(subtitle)}\n"
    text += _("formats_hint_youtube" if platform == "youtube" else "formats_hint")

    choice_markup = await _choice_keyboard(url, title, _, platform)
    for thumb_url in thumbnails:
        for photo in (thumb_url, None):  # 1) let Telegram fetch it, 2) upload it
            if photo is None:
                data = await _fetch_image(thumb_url)
                if data is None:
                    break
                photo = BufferedInputFile(data, filename="cover.jpg")
            try:
                await message.answer_photo(
                    photo=photo,
                    caption=text,
                    reply_markup=choice_markup,
                    parse_mode="HTML",
                    request_timeout=_SEND_TIMEOUT,
                )
                return
            except (TelegramBadRequest, TelegramNotFound):
                continue
            except TelegramNetworkError:
                break

    await safe_send(message, text, reply_markup=choice_markup, parse_mode="HTML")


# Platforms whose single-video links get the YouTube-style preview with the
# "🎬 Video / 🎧 Audio" choice (photos / slideshows are downloaded directly).
PREVIEW_PLATFORMS = {"instagram", "tiktok"}

# "original sound - user" is TikTok's / Instagram's placeholder, not a song.
_PLACEHOLDER_TRACK = re.compile(
    r"original sound|original audio|оригинальный звук|son original|suara asli|asl ovoz",
    re.I,
)


def _media_title(meta: dict) -> str:
    """Human title for a short video: real music track, else the caption's first line."""
    track = str(meta.get("track") or "")
    if track and not _PLACEHOLDER_TRACK.search(track):
        artist = str(meta.get("artist") or "")
        return f"{artist} - {track}" if artist else track
    title = str(meta.get("title") or "")
    if title.lower().startswith("video by "):  # Instagram's generic title
        title = ""
    for text in (str(meta.get("description") or ""), title):
        for line in text.splitlines():
            words = [w for w in line.split() if not w.startswith(("#", "@"))]
            if words:
                return " ".join(words)[:80]
    who = meta.get("uploader") or meta.get("channel") or ""
    site = "TikTok" if "tiktok" in str(meta.get("extractor_key") or "").lower() else "Instagram"
    return f"{who} · {site}" if who else ""


def _media_is_video(meta: dict) -> bool:
    """True for a single video post; photo posts / slideshows / carousels -> False."""
    if meta.get("_type") in ("playlist", "multi_video"):
        return False
    formats = meta.get("formats") or []
    if any(f.get("vcodec") not in (None, "none") for f in formats):
        return True
    return str(meta.get("ext") or "").lower() in {"mp4", "mov", "webm"}


# --------------------------------------------------------------------------- #
# TikTok fallback (tiktok.com blocked): tikwm metadata + Telegram fetches the
# media by URL from TikTok's CDN (Telegram's servers are not blocked).
# --------------------------------------------------------------------------- #
def _tiktok_title(info: tiktok_fallback.TikTokInfo) -> str:
    """Real song name, else the caption without hashtags, else the author."""
    if info.music_title and not info.music_is_original and not _PLACEHOLDER_TRACK.search(info.music_title):
        return f"{info.music_author} - {info.music_title}" if info.music_author else info.music_title
    words = [w for w in info.title.split() if not w.startswith(("#", "@"))]
    if words:
        return " ".join(words)[:80]
    return f"{info.author} · TikTok" if info.author else "TikTok"


async def _tiktok_preview_via_tikwm(
    message: Message, _: Callable[..., str], url: str, status: Message
) -> bool:
    """Preview (or, for photo slideshows, the photos) through tikwm. False if tikwm failed."""
    info = await tiktok_fallback.fetch_info(url)
    if info is None:
        return False
    if info.is_slideshow:
        await _tiktok_via_url(message, _, url, False, None, await _link_ref(url, "tiktok"), None, status, info)
        return True
    await safe_delete(status)
    subtitle = f"👤 {info.author}" + (f" (@{info.author_id})" if info.author_id else "")
    await _send_choice_preview(
        message, _, url, _tiktok_title(info), "tiktok",
        [info.cover] if info.cover else [], subtitle=subtitle,
    )
    return True


async def _tiktok_via_url(
    message: Message,
    _: Callable[..., str],
    url: str,
    as_audio: bool,
    title_hint: Optional[str],
    ref_id: Optional[int],
    download_id: Optional[int],
    status: Message,
    info: Optional[tiktok_fallback.TikTokInfo] = None,
) -> None:
    """Send a TikTok video / sound / slideshow by URL (Telegram downloads it)."""
    info = info or await tiktok_fallback.fetch_info(url)
    if info is None:
        await safe_delete(status)
        await safe_send(message, _("site_unreachable"))
        await _finish(download_id, "failed", error="tikwm: no data")
        return

    sent: Optional[Message] = None
    media_type = "audio" if as_audio else "video"
    try:
        if info.is_slideshow and not as_audio:
            media = [
                InputMediaPhoto(media=u, caption=branded("", _, "photo") if i == 0 else None)
                for i, u in enumerate(info.images[:10])
            ]
            await message.answer_media_group(media=media, request_timeout=_SEND_TIMEOUT)
            media_type = "photo"
        elif as_audio and info.music_url:
            title = (title_hint or _tiktok_title(info))[:64]
            sent = await message.answer_audio(
                audio=info.music_url,
                title=title,
                performer=(info.music_author or info.author)[:64] or None,
                caption=branded("", _, "audio"),
                reply_markup=_audio_keyboard(_, None, ref_id),
                request_timeout=_SEND_TIMEOUT,
            )
        else:
            last_exc: Optional[Exception] = None
            for video_url in dict.fromkeys(u for u in (info.video_url, info.video_url_hd) if u):
                try:
                    sent = await message.answer_video(
                        video=video_url,
                        caption=branded("", _, "video"),
                        reply_markup=_video_keyboard(_, ref_id),
                        supports_streaming=True,
                        request_timeout=_SEND_TIMEOUT,
                    )
                    break
                except (TelegramBadRequest, TelegramNotFound) as exc:  # Telegram could not fetch it
                    last_exc = exc
            if sent is None:
                raise last_exc or RuntimeError("no video url")
    except Exception as exc:  # noqa: BLE001
        logger.warning("TikTok send-by-URL failed for %s: %s", url, exc)
        await safe_delete(status)
        await safe_send(message, _("download_failed"))
        await _finish(download_id, "failed", error=f"tikwm send: {exc}")
        return

    await safe_delete(status)
    await _finish(download_id, "done")

    # Cache the Telegram file_id (instant repeats) and, for audio, add the
    # effects button — it fetches the file back from Telegram by file_id.
    file_obj = (sent.audio or sent.video) if sent is not None else None
    if file_obj is None:
        return
    try:
        async with AsyncSessionLocal() as session:
            row = await crud.save_cached_media(
                session, url, "tiktok", media_type, file_obj.file_id,
                file_obj.file_size, title_hint or _tiktok_title(info),
            )
        if media_type == "audio":
            await safe_edit_reply_markup(
                sent, reply_markup=_audio_keyboard(_, _cached_fx_token(row.id), ref_id)
            )
    except Exception:  # noqa: BLE001 - caching is best-effort
        logger.debug("TikTok cache save failed for %s", url, exc_info=True)


async def _media_preview_background(
    message: Message, _: Callable[..., str], url: str, platform: str, status: Message
) -> None:
    """
    Probe an Instagram / TikTok link: a video gets the YouTube-style preview
    with the Video / Audio choice; photos / slideshows (or a failed probe)
    keep the old behaviour and are downloaded straight away.
    """
    if platform == "tiktok" and tiktok_fallback.direct_blocked():
        if await _tiktok_preview_via_tikwm(message, _, url, status):
            return
        _schedule_download(message, _, url, platform, as_audio=False, status=status)
        return

    try:
        meta = await asyncio.wait_for(downloader.probe(url, platform), timeout=15)
    except Exception as exc:  # noqa: BLE001 - login wall / timeout -> old flow
        logger.info("%s probe failed (%s) — downloading directly: %s", platform, exc, url)
        meta = None
        if platform == "tiktok" and (
            isinstance(exc, asyncio.TimeoutError) or tiktok_fallback.is_network_error(str(exc))
        ):
            tiktok_fallback.mark_blocked()
            if await _tiktok_preview_via_tikwm(message, _, url, status):
                return

    if not meta or not _media_is_video(meta):
        _schedule_download(message, _, url, platform, as_audio=False, status=status)
        return

    await safe_delete(status)
    channel = meta.get("channel") or meta.get("uploader_id") or ""
    uploader = meta.get("uploader") or channel
    subtitle = f"👤 {uploader}" + (f" (@{channel})" if channel and channel != uploader else "")
    thumbs = [str(meta["thumbnail"])] if meta.get("thumbnail") else []
    await _send_choice_preview(
        message, _, url, _media_title(meta), platform, thumbs, subtitle=subtitle,
    )


async def _start_youtube_bulk(
    message: Message, _: Callable[..., str], url: str
) -> None:
    status = await send_processing_message(message)
    spawn(_bulk_probe_background(message, _, url, status))


async def _bulk_probe_background(
    message: Message, _: Callable[..., str], url: str, status: Message
) -> None:
    try:
        title, items, is_collection = await downloader.list_entries(
            url, platform="youtube", max_items=_BULK_MAX
        )
    except DownloadError as exc:
        logger.warning("Bulk probe failed (%s): %s", exc.key, exc.detail)
        await safe_delete(status)
        await safe_send(message, _error_text(_, exc, files=None))
        return
    except Exception:
        logger.exception("Unexpected bulk probe error for %s", url)
        await safe_delete(status)
        await safe_send(message, _("download_failed"))
        return

    await safe_delete(status)

    if not is_collection or not items:
        await safe_send(message, _("bulk_empty"))
        return

    if len(items) < 2:
        single_url, single_title = items[0]
        if not single_title:
            try:
                single_title = await asyncio.wait_for(
                    asyncio.to_thread(_fetch_youtube_title, single_url),
                    timeout=_YT_TITLE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning("YouTube title fetch timed out for %s", single_url)
                single_title = ""
            except Exception:
                single_title = ""
        await _send_youtube_preview(message, _, single_url, single_title)
        return

    token = uuid.uuid4().hex[:16]
    await _set_bulk(token, title, items)
    markup = _bulk_confirm_keyboard(token, _)
    text = _(
        "bulk_confirm",
        title=html.escape(title or _("youtube_link_detected")),
        count=min(len(items), _BULK_MAX),
    )
    await safe_send(message, text, reply_markup=markup, parse_mode="HTML")


async def _set_bulk(token: str, title: str, items: list[tuple[str, str]]) -> None:
    await cache_set(f"bulk:{token}", {"title": title, "items": items}, ttl=_TOKEN_TTL)


async def _pop_bulk(token: str) -> Optional[tuple[str, list[list[str]]]]:
    val = await cache_pop(f"bulk:{token}")
    if not isinstance(val, dict) or not val.get("items"):
        return None
    return str(val.get("title") or ""), [
        [str(u), str(t)] for u, t in val["items"]
    ]


def _bulk_confirm_keyboard(token: str, _: Callable[..., str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎬 Video", callback_data=f"bulkv:{token}"),
                InlineKeyboardButton(text="🎵 Audio", callback_data=f"bulka:{token}"),
            ],
            [InlineKeyboardButton(text=_("cancel"), callback_data=f"bulkx:{token}")],
        ]
    )


@router.callback_query(
    F.data.startswith("bulkv:")
    | F.data.startswith("bulka:")
    | F.data.startswith("bulkx:")
)
async def handle_bulk_choice(callback: CallbackQuery, _: Callable[..., str]) -> None:
    await callback.answer()

    if not callback.data or not callback.message:
        return
    try:
        action, token = callback.data.split(":", 1)
    except ValueError:
        return

    entry = await _pop_bulk(token)
    if entry is None:
        await callback.message.answer(_("link_expired"))
        return
    await safe_edit_reply_markup(callback.message, reply_markup=None)

    _title, items = entry

    if action == "bulkx":
        await safe_edit(callback.message, _("cancel"))
        return

    as_audio = action == "bulka"
    spawn(_multi_download_background(
        callback.message, _, items, "youtube", as_audio,
        user_id=user_id_of_callback(callback),
    ))


async def _multi_download_background(
    message: Message,
    _: Callable[..., str],
    items: list[list[str]],
    platform: str,
    as_audio: bool,
    user_id: Optional[int] = None,
) -> None:
    total = len(items)
    status: Optional[Message] = None
    try:
        status = await message.answer(_("bulk_started", total=total))
    except Exception:
        logger.debug("Could not send bulk status", exc_info=True)
    done, failed = 0, 0
    for i, (item_url, item_title) in enumerate(items, 1):
        if status is not None:
            await safe_edit(
                status,
                _("bulk_progress", current=i, total=total, title=item_title or ""),
            )
        try:
            ok = await _perform_bulk_item(
                message, _, item_url, platform, as_audio, item_title or None,
                user_id=user_id,
            )
            if ok:
                done += 1
            else:
                failed += 1
        except Exception:
            logger.exception("Bulk item failed for %s", item_url)
            failed += 1

    if status is not None:
        await safe_delete(status)
    await safe_send(message, _("bulk_done", done=done, failed=failed))


async def _perform_bulk_item(
    message: Message,
    _: Callable[..., str],
    url: str,
    platform: str,
    as_audio: bool,
    title_hint: Optional[str] = None,
    user_id: Optional[int] = None,
) -> bool:
    media_type = "audio" if as_audio else "video"
    user_id = user_id or _user_id_from(message)
    download_id: Optional[int] = None
    try:
        async with AsyncSessionLocal() as session:
            row = await crud.create_download(
                session, user_id, url, platform, media_type
            )
            download_id = row.id
    except Exception:
        logger.exception("Bulk history insert failed")

    try:
        result: DownloadResult = await asyncio.wait_for(
            downloader.download(
                url, platform=platform, as_audio=as_audio,
                friendly_name=title_hint or None,
            ),
            timeout=_BULK_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning("Bulk item timed out after 45s for %s", url)
        await safe_send(message, _("download_timeout", seconds=int(_BULK_TIMEOUT)))
        await _finish(download_id, "failed", error="timeout")
        return False
    except DownloadError as exc:
        logger.warning("Bulk item failed (%s): %s", url, exc.detail)
        await safe_send(message, _error_text(_, exc, files=None))
        await _finish(download_id, "failed", error=exc.detail)
        return False
    except Exception:
        logger.exception("Unexpected bulk item error for %s", url)
        await safe_send(message, _("download_failed"))
        await _finish(download_id, "failed", error="unexpected")
        return False

    files = [result.file_path] + list(result.extra_files)
    caption = ""

    thumb: Optional[Path] = None
    if result.content_type in ("audio", "video"):
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            candidate = result.file_path.with_suffix(ext)
            if candidate.exists():
                thumb = candidate
                break

    cleanup_targets = files + ([thumb] if thumb else [])
    sent_msg: Optional[Message] = None
    try:
        if result.content_type == "image" and len(files) > 1:
            await safe_send(message, _("image_post"))
            media = [
                InputMediaPhoto(media=FSInputFile(f), caption=(branded(caption, _, "photo") if idx == 0 else None))
                for idx, f in enumerate(files[:10])
            ]
            try:
                await _send_with_retry(
                    lambda: message.answer_media_group(media=media, request_timeout=_SEND_TIMEOUT)
                )
            except (TelegramBadRequest, TelegramNotFound, TelegramNetworkError):
                for image in files:
                    sent_msg = await _send_file(message, image, "image", caption, _)
        else:
            sent_msg = await _send_file(
                message, files[0], result.content_type, caption, _,
                title=title_hint or result.title, performer=result.performer,
                duration=int(result.duration or 0), thumbnail=thumb,
                ref_id=await _link_ref(url, platform, title_hint),
            )
    except Exception:
        logger.exception("Bulk item send failed for %s", url)
        sent_msg = None

    if result.watermarked:
        await safe_send(message, _("snapchat_watermark_fallback"))

    # A long video only fits 50 MB at a lower quality than picked: say so.
    if quality and result.height:
        wanted = 720 if quality == "best" else int(quality)
        if result.height < wanted and sent_msg:
            label = _("quality_best") if quality == "best" else f"{quality}p"
            await safe_send(message, _("quality_downgraded", wanted=label, got=result.height))

    if sent_msg:
        file_id = None
        if sent_msg.video:
            file_id = sent_msg.video.file_id
        elif sent_msg.audio:
            file_id = sent_msg.audio.file_id
        elif sent_msg.document:
            file_id = sent_msg.document.file_id
        elif sent_msg.photo:
            file_id = sent_msg.photo[-1].file_id
        if file_id:
            try:
                async with AsyncSessionLocal() as session:
                    await crud.save_cached_media(
                        session, url, platform,
                        cache_type if result.content_type == "video" else result.content_type,
                        file_id, result.filesize, result.title,
                    )
            except Exception:
                logger.exception("Bulk cache save failed")

    await _finish(download_id, "done", file_path=str(result.file_path), file_size=result.filesize)
    await downloader.cleanup(cleanup_targets)
    return True


@router.callback_query(F.data.startswith("ytv:") | F.data.startswith("yta:"))
async def handle_youtube_choice(callback: CallbackQuery, _: Callable[..., str]) -> None:
    await callback.answer()

    if not callback.data or not callback.message:
        return

    try:
        action, token = callback.data.split(":", 1)
    except ValueError:
        await callback.message.answer(_("error_generic"))
        return

    entry = await _pop_choice(token)
    if not entry:
        await callback.message.answer(_("link_expired"))
        return

    url, title_hint, platform = entry
    as_audio = action == "yta"
    await safe_edit_reply_markup(callback.message, reply_markup=None)

    status = await send_processing_message(callback.message)

    _schedule_download(
        callback.message, _, url, platform, as_audio=as_audio,
        status=status, title_hint=title_hint,
        user_id=user_id_of_callback(callback),
    )


@router.callback_query(F.data.startswith("ytq:"))
async def handle_youtube_quality(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """A quality button under a YouTube preview: download the video at it."""
    try:
        _prefix, quality, token = (callback.data or "").split(":", 2)
    except ValueError:
        await callback.answer()
        return
    if quality not in VIDEO_QUALITIES or callback.message is None:
        await callback.answer()
        return
    entry = await _pop_choice(token)
    if not entry:
        await callback.answer(_("link_expired"), show_alert=True)
        return
    label = _("quality_best") if quality == "best" else f"{quality}p"
    await callback.answer(_("quality_picked", quality=label))

    url, title_hint, platform = entry
    await safe_edit_reply_markup(callback.message, reply_markup=None)
    status = await send_processing_message(callback.message)
    _schedule_download(
        callback.message, _, url, platform, as_audio=False,
        status=status, title_hint=title_hint,
        user_id=user_id_of_callback(callback), quality=quality,
    )


@router.callback_query(F.data.startswith("sw:"))
async def handle_switch_format(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """
    "🎧 Audiosini olish" under a video / "🎬 Videosini olish" under an audio:
    download the same link in the other format (instant when cached).
    """
    try:
        _prefix, kind, raw_id = (callback.data or "").split(":")
        ref_id = int(raw_id)
    except ValueError:
        await callback.answer()
        return
    async with AsyncSessionLocal() as session:
        ref = await crud.get_link_ref(session, ref_id)
    if ref is None or callback.message is None or kind not in ("a", "v"):
        await callback.answer(_("link_expired"), show_alert=True)
        return
    await callback.answer(_("switch_to_audio" if kind == "a" else "switch_to_video"))

    title = ref.title
    audio = callback.message.audio
    if not title and audio is not None:
        title = audio.title
    status = await send_processing_message(callback.message)
    _schedule_download(
        callback.message, _, ref.url, ref.platform, as_audio=(kind == "a"),
        status=status, title_hint=title, user_id=callback.from_user.id,
    )


# Bot API getFile limit: bigger files cannot be fetched back from Telegram.
_TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024


@router.callback_query(F.data.startswith("rc:"))
async def handle_recognize_video(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """
    "🔍 Qo'shiqni aniqlash" under a downloaded video: find the song(s) in it.

    Videos up to 20 MB are fetched back from Telegram (no new request to the
    platform). Bigger ones are re-downloaded from the original link as audio
    only, which is small and fast.
    """
    message = callback.message
    if message is None:
        await callback.answer()
        return
    try:
        ref_id = int((callback.data or "").split(":")[1])
    except (IndexError, ValueError):
        ref_id = 0
    user_id = callback.from_user.id
    await callback.answer(_("shazam_searching"))

    from handlers import shazam  # local: shazam imports this module's helpers

    media = message.video or message.document
    if media is not None and (media.file_size or 0) <= _TG_DOWNLOAD_LIMIT:
        shazam.schedule_recognition(message, "video", media.file_id, user_id, _)
        return

    ref = None
    if ref_id:
        async with AsyncSessionLocal() as session:
            ref = await crud.get_link_ref(session, ref_id)
    if ref is None:
        await safe_send(message, _("shazam_file_too_big"))
        return
    if not check_rate_limit(user_id):
        await safe_send(message, _("too_many_downloads"))
        return
    spawn(_recognize_link_background(message, _, ref.url, ref.platform, user_id))


async def _recognize_link_background(
    message: Message, _: Callable[..., str], url: str, platform: str, user_id: int
) -> None:
    """Re-download `url` as audio and run multi-song recognition on it."""
    from handlers import shazam

    status = await send_processing_message(message)
    files: list[Path] = []
    try:
        async with user_download_gate(user_id):
            result = await downloader.download(url, platform, as_audio=True)
            files = [result.file_path, *result.extra_files]
            await shazam.recognize_path(message, result.file_path, "video", user_id, _, status)
    except DownloadError as exc:
        logger.warning("Recognize-by-link download failed (%s): %s", exc.key, exc.detail)
        await safe_delete(status)
        await safe_send(message, _error_text(_, exc, files=None))
    except Exception:  # noqa: BLE001 - absolute safety net
        logger.exception("Recognize-by-link failed for %s", url)
        await safe_delete(status)
        await safe_send(message, _("error_generic"))
    finally:
        if files:
            await downloader.cleanup(files)


@router.callback_query(F.data.startswith("ext:"))
async def cb_extract_audio(callback: CallbackQuery, _: Callable[..., str]) -> None:
    await callback.answer()

    try:
        cache_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.message.answer(_("error_generic"))
        return

    cached_url: Optional[str] = None
    cached_platform: Optional[str] = None
    cached_caption: Optional[str] = None

    async with AsyncSessionLocal() as session:
        cached = await crud.get_cached_media_by_id(session, cache_id)
        if not cached:
            await callback.message.answer(_("video_unavailable"))
            return

        cached_audio = await crud.get_cached_media(session, cached.url, "audio")
        if cached_audio:
            switch_ref = await _link_ref(cached.url, cached.platform, cached.caption)
            await _send_with_retry(
                lambda: callback.message.answer_audio(
                    cached_audio.file_id, caption=_caption(_, "caption_audio"),
                    reply_markup=_audio_keyboard(_, _cached_fx_token(cached_audio.id), switch_ref),
                    request_timeout=_SEND_TIMEOUT,
                )
            )
            return

        cached_url = cached.url
        cached_platform = cached.platform
        cached_caption = cached.caption

    status = await send_processing_message(callback.message)

    _schedule_download(
        callback.message, _, cached_url, cached_platform,
        as_audio=True, status=status, title_hint=cached_caption,
        user_id=user_id_of_callback(callback),
    )


async def _perform_download(
    message: Message,
    _: Callable[..., str],
    url: str,
    platform: str,
    as_audio: bool,
    status: Message,
    title_hint: Optional[str] = None,
    *,
    user_id: Optional[int] = None,
    quality: Optional[str] = None,
) -> None:
    download_id: Optional[int] = None
    media_type = "audio" if as_audio else "video"
    if as_audio or quality not in VIDEO_QUALITIES:
        quality = None
    # Each picked quality is its own cached file ("video_720"); the plain
    # "video" entry stays the default (no picker / other platforms).
    cache_type = f"video_{quality}" if quality else media_type
    user_id = user_id or _user_id_from(message)
    # Id for the "🎧 Audio / 🎬 Video" switch button under the result.
    ref_id = await _link_ref(url, platform, title_hint)

    try:
        async with AsyncSessionLocal() as session:
            cached = await crud.get_cached_media(session, url, cache_type)
            if cached:
                logger.info("Found cached media for %s", url)
                await safe_delete(status)

                cached_file_id = cached.file_id
                cached_fx = _cached_fx_token(cached.id)
                try:
                    if media_type == "audio":
                        await _send_with_retry(
                            lambda: message.answer_audio(
                                cached_file_id, caption=_caption(_, "caption_audio"),
                                reply_markup=_audio_keyboard(_, cached_fx, ref_id), request_timeout=_SEND_TIMEOUT,
                            )
                        )
                    elif media_type == "video":
                        await _send_with_retry(
                            lambda: message.answer_video(
                                cached_file_id, caption=_caption(_, "caption_video"),
                                reply_markup=_video_keyboard(_, ref_id), request_timeout=_SEND_TIMEOUT,
                            )
                        )
                    else:
                        await _send_with_retry(
                            lambda: message.answer_document(
                                cached_file_id, caption=_caption(_, "caption_document"),
                                reply_markup=add_to_group_keyboard(), request_timeout=_SEND_TIMEOUT,
                            )
                        )

                    await crud.create_download(session, user_id, url, platform, media_type)
                    return
                except Exception as exc:
                    logger.warning("Cached file_id expired or failed: %s", exc)

            row = await crud.create_download(
                session, user_id=user_id, url=url, platform=platform, content_type=media_type,
            )
            download_id = row.id
    except Exception:
        logger.exception("Failed to handle download history/cache")

    friendly = title_hint
    if not friendly and platform == "youtube":
        try:
            friendly = await asyncio.wait_for(
                asyncio.to_thread(_fetch_youtube_title, url),
                timeout=_YT_TITLE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.warning("YouTube title fetch timed out for %s", url)
            friendly = None
        except Exception:
            logger.exception("YouTube metadata fetch failed for %s", url)
            friendly = None

    # tiktok.com is blocked on this network -> tikwm + Telegram "send by URL".
    if platform == "tiktok" and tiktok_fallback.direct_blocked():
        await _tiktok_via_url(message, _, url, as_audio, title_hint, ref_id, download_id, status)
        return

    try:
        result: DownloadResult = await asyncio.wait_for(
            downloader.download(
                url, platform=platform, as_audio=as_audio, friendly_name=friendly,
                quality=quality,
            ),
            timeout=_DOWNLOAD_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning("Download timed out after %ss for %s", _DOWNLOAD_TIMEOUT, url)
        await safe_delete(status)
        await safe_send(message, _("download_timeout", seconds=int(_DOWNLOAD_TIMEOUT)))
        await _finish(download_id, "failed", error="timeout")
        return
    except DownloadError as exc:
        if platform == "tiktok" and exc.key == "site_unreachable":
            tiktok_fallback.mark_blocked()
            await _tiktok_via_url(message, _, url, as_audio, title_hint, ref_id, download_id, status)
            return
        logger.warning("Download failed (%s): %s", exc.key, exc.detail)
        await safe_delete(status)
        await safe_send(message, _error_text(_, exc, files=None))
        await _finish(download_id, "failed", error=exc.detail)
        return
    except Exception:
        logger.exception("Unexpected error while downloading %s", url)
        await safe_delete(status)
        await safe_send(message, _("download_failed"))
        await _finish(download_id, "failed", error="unexpected")
        return

    files = [result.file_path] + list(result.extra_files)
    caption = ""

    thumb: Optional[Path] = None
    if result.content_type in ("audio", "video"):
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            candidate = result.file_path.with_suffix(ext)
            if candidate.exists():
                thumb = candidate
                break

    cleanup_targets = files + ([thumb] if thumb else [])
    if len(files) > 1 and result.content_type != "image":
        await safe_send(message, _("split_notice", count=len(files)))

    sent_msg = None
    try:
        duration = int(result.duration or 0)
        if result.content_type == "image":
            if len(files) > 1:
                notice = _("instagram_image_post") if platform == "instagram" else _("image_post")
                await safe_send(message, notice)
                media = [
                    InputMediaPhoto(media=FSInputFile(f), caption=(branded(caption, _, "photo") if idx == 0 else None))
                    for idx, f in enumerate(files[:10])
                ]
                try:
                    await _send_with_retry(
                        lambda: message.answer_media_group(media=media, request_timeout=_SEND_TIMEOUT)
                    )
                except (TelegramBadRequest, TelegramNotFound, TelegramNetworkError):
                    logger.warning("Media group send failed for %s, sending photos individually", url)
                    for image in files:
                        sent_msg = await _send_file(message, image, "image", caption, _)
            else:
                sent_msg = await _send_file(message, files[0], "image", caption, _)
        elif len(files) > 1:
            for part in files:
                sent_msg = await _send_file(message, part, "document", caption, _)
        else:
            sent_msg = await _send_file(
                message, files[0], result.content_type, caption, _,
                title=title_hint or result.title, performer=result.performer,
                duration=duration, thumbnail=thumb, ref_id=ref_id,
            )

    except DownloadError as exc:
        await safe_delete(status)
        await safe_send(message, _error_text(_, exc, files=files))
        await _finish(download_id, "failed", error=exc.detail)
        await downloader.cleanup(cleanup_targets)
        return

    if result.watermarked:
        await safe_send(message, _("snapchat_watermark_fallback"))

    if sent_msg:
        file_id = None
        if sent_msg.video:
            file_id = sent_msg.video.file_id
        elif sent_msg.audio:
            file_id = sent_msg.audio.file_id
        elif sent_msg.document:
            file_id = sent_msg.document.file_id
        elif sent_msg.photo:
            file_id = sent_msg.photo[-1].file_id

        if file_id:
            try:
                async with AsyncSessionLocal() as session:
                    await crud.save_cached_media(
                        session, url, platform, result.content_type,
                        file_id, result.filesize, result.title,
                    )
            except Exception:
                logger.exception("Failed to save to cache")

    await safe_delete(status)

    await _finish(download_id, "done", file_path=str(result.file_path), file_size=result.filesize)
    # Keep a sent audio file on disk so the "Audio effektlar" button can still
    # use it; the cleanup worker removes it after ~5 h (see services/cleanup.py).
    if result.content_type == "audio" and len(files) == 1:
        cleanup_targets = [t for t in cleanup_targets if t != files[0]]
    await downloader.cleanup(cleanup_targets)


def _error_text(
    _: Callable[..., str],
    exc: DownloadError,
    files: Optional[list[Path]],
) -> str:
    if exc.key == "file_too_large":
        size_mb = 0.0
        if files:
            size_mb = round(sum(f.stat().st_size for f in files) / 1024 / 1024, 1)
        return _("file_too_large", size=size_mb, limit=settings.max_file_size_mb)
    return _(exc.key)


async def _finish(
    download_id: Optional[int],
    status: str,
    file_path: Optional[str] = None,
    file_size: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    if download_id is None:
        return
    try:
        async with AsyncSessionLocal() as session:
            await crud.finish_download(
                session, download_id, status=status,
                file_path=file_path, file_size=file_size, error=error,
            )
    except Exception:
        logger.exception("Failed to update download record %s", download_id)


__all__ = ["router", "downloader"]