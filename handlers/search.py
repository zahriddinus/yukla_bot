"""
handlers/search.py — global music search via YouTube Music.

User types ANY song name / artist name -> bot searches YouTube Music
-> shows 10 results (10 per page) with numbered buttons
-> user picks one -> bot downloads it as native audio (m4a/webm, no
   conversion) with cover art and sends it back.

Pagination: ⬅️ / ➡️ buttons. Cancel: ❌ button.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from aiogram import F, Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
)
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import yt_dlp

from config import settings
from database import AsyncSessionLocal
from database import crud
from handlers.download import (
    _audio_keyboard,
    _cached_fx_token,
    _fx_token_for,
    _link_ref,
    downloader,
)
from services import fast_stream
from services.downloader import DownloadError
from services.signature import branded
from services.task_manager import check_rate_limit, spawn, user_download_gate
from services.search_rank import MAX_SECONDS, rank_results
from services.youtube_search import search_via_api
from utils.telegram import (
    safe_delete,
    safe_edit,
    safe_send,
    send_processing_message,
    user_id_of,
    user_id_of_callback,
)
from utils.url_utils import extract_youtube_video_id

logger = logging.getLogger(__name__)

router: Router = Router(name="search")

# Temporary storage: search results per token
# {token: {"query": str, "results": list, "page": int}}
_search_cache: dict[str, dict[str, Any]] = {}

# In-memory audio cache keyed by the YouTube video URL.
# Repeat picks of the same song are served instantly from here.
# {url: {"path": Path, "thumb": Path | None, "title": str,
#        "performer": str, "duration": int}}
_audio_cache: dict[str, dict[str, Any]] = {}

CACHE_MAX = 100             # keep at most 100 recent downloads


def _evict_cached_file(entry: Optional[dict[str, Any]]) -> None:
    """Delete the files behind a cached entry (best effort)."""
    if not entry:
        return
    for key in ("path", "thumb"):
        target = entry.get(key)
        if target is None:
            continue
        try:
            path = target if isinstance(target, Path) else Path(target)
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not delete cached file %s", target, exc_info=True)


def _store_audio_cache(url: str, entry: dict[str, Any]) -> None:
    """Insert a cached entry, evicting (and deleting) the oldest ones."""
    if url in _audio_cache:
        return
    while len(_audio_cache) >= CACHE_MAX:
        try:
            old_url, old_entry = next(iter(_audio_cache.items()))
        except StopIteration:
            break
        _audio_cache.pop(old_url, None)
        _evict_cached_file(old_entry)
    _audio_cache[url] = entry

RESULTS_PER_PAGE = 10
# One YouTube API search costs the same 100 quota units for 8 or 50 results,
# so always fetch FETCH_RESULTS, rank them once, cache the whole list and
# hand every caller the slice it asked for.
FETCH_RESULTS = 30
TOTAL_RESULTS = 30          # text search: up to 3 pages of 10
CACHE_MAX_TOKENS = 50       # keep at most this many active searches in memory

# Query-level search cache: typing the same query again within the TTL
# returns the previous results instantly, without hitting YouTube.
# {query_lower: (timestamp, results)}
_query_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
QUERY_CACHE_TTL = 600       # 10 minutes

# Lets the "no API key" notice be logged only once (per process) instead of
# on every single search, while still confirming the yt-dlp fallback path.
_logged_no_api_key = False


def _search_cached(query: str) -> list[dict[str, Any]] | None:
    """Return cached search results for a query, or None when stale/missing."""
    entry = _query_cache.get(query.lower())
    if not entry:
        return None
    ts, results = entry
    if time.time() - ts > QUERY_CACHE_TTL:
        _query_cache.pop(query.lower(), None)
        return None
    return results


def _store_search(query: str, results: list[dict[str, Any]]) -> None:
    """Cache search results for a query, evicting the oldest entry when full."""
    _query_cache[query.lower()] = (time.time(), results)
    if len(_query_cache) > 50:
        oldest = min(_query_cache, key=lambda k: _query_cache[k][0])
        _query_cache.pop(oldest, None)


def _search_sync(query: str, limit: int = TOTAL_RESULTS) -> list[dict[str, Any]]:
    """
    Search YouTube (blocking) — yt-dlp fallback.

    Used when no `YOUTUBE_API_KEY` is configured or the fast API returned
    nothing. Returns a list of result dicts.

    Each dict: {title, duration, url, uploader}
    """
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "noplaylist": True,
        "default_search": f"ytsearch{limit}",
    }
    if settings.youtube_proxy:
        ydl_opts["proxy"] = settings.youtube_proxy
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        entries = info.get("entries") or []

    results: list[dict[str, Any]] = []
    for entry in entries:
        if not entry:
            continue
        video_id = entry.get("id")
        if not video_id:
            continue
        duration = entry.get("duration") or 0
        # Albums are kept (people download them once); 10-hour loops are not.
        if duration and duration > MAX_SECONDS:
            continue
        results.append(
            {
                "title": entry.get("title") or "Noma'lum",
                "duration": duration,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "uploader": entry.get("uploader") or entry.get("channel") or "",
            }
        )
    return results


def _fmt_duration(seconds: float) -> str:
    """Convert seconds to m:ss, or h:mm:ss from one hour up."""
    seconds = int(seconds or 0)
    hours, rest = divmod(seconds, 3600)
    if hours:
        return f"{hours}:{rest // 60:02d}:{rest % 60:02d}"
    return f"{seconds // 60}:{seconds % 60:02d}"


def _escape_html(text: str) -> str:
    """Escape HTML special chars for Telegram HTML parse mode."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _build_text(
    results: list[dict[str, Any]], page: int, total: int, query: str, icon: str = "🔍"
) -> str:
    """Build the compact text listing results for the current page."""
    start = page * RESULTS_PER_PAGE
    end = start + RESULTS_PER_PAGE
    page_items = results[start:end]

    lines: list[str] = [f"{icon} <b>{_escape_html(query)}</b>", ""]
    for i, item in enumerate(page_items, start=start + 1):
        raw = " ".join(str(item["title"]).split())   # collapse runs of spaces
        hint = item.get("artist_hint") or ""
        if hint:                                  # "Onajon · Shohruhxon"
            hint = hint[:25]
            room = max(20, 55 - len(hint) - 3)
            if len(raw) > room:
                raw = raw[:room - 3] + "..."
            raw = f"{raw} · {hint}"
        elif len(raw) > 55:
            raw = raw[:52] + "..."
        title = _escape_html(raw)
        duration = _fmt_duration(item["duration"])
        mark = "💿 " if item.get("is_album") else ""
        lines.append(f"<b>{i}.</b> {mark}{title}  <b>{duration}</b>")

    return "\n".join(lines)


def _build_keyboard(
    token: str, results: list[dict[str, Any]], page: int
) -> InlineKeyboardMarkup:
    """Build the numbered buttons + pagination keyboard."""
    start = page * RESULTS_PER_PAGE
    end = start + RESULTS_PER_PAGE
    page_items = results[start:end]

    numbers = list(range(start + 1, start + len(page_items) + 1))
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for n in numbers:
        row.append(
            InlineKeyboardButton(text=str(n), callback_data=f"srch:{token}:{n}")
        )
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    total_pages = max(1, (len(results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(text="⬅️", callback_data=f"page:{token}:{page - 1}")
        )
    else:
        nav.append(
            InlineKeyboardButton(text="⬅️", callback_data=f"first:{token}")
        )
    nav.append(InlineKeyboardButton(text="❌", callback_data=f"cancel:{token}"))
    if page < total_pages - 1:
        nav.append(
            InlineKeyboardButton(text="➡️", callback_data=f"page:{token}:{page + 1}")
        )
    else:
        nav.append(
            InlineKeyboardButton(text="➡️", callback_data=f"last:{token}")
        )
    rows.append(nav)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def _cache_put(token: str, data: dict[str, Any]) -> None:
    """Store a search session, evicting the oldest if the cache is full."""
    if len(_search_cache) >= CACHE_MAX_TOKENS:
        oldest = next(iter(_search_cache))
        _search_cache.pop(oldest, None)
    _search_cache[token] = data


@router.message(F.text & ~F.text.startswith("/") & ~F.text.contains("http"))
async def handle_search(message: Message, _) -> None:
    """
    Handle a plain-text message (not a command, not a URL) as a search query.

    Sends the query to YouTube, shows the top 10 results with buttons.
    """
    query = (message.text or "").strip()
    if not query or len(query) < 2 or len(query) > 100:
        return

    # The YouTube search is a network round-trip: run it off the update
    # handler (FIX 2) so the update itself finishes immediately.
    spawn(_search_background(message, query, _))


class SearchFailed(Exception):
    """Both the YouTube API and the yt-dlp fallback failed."""


async def search_songs(query: str, limit: int = TOTAL_RESULTS) -> list[dict[str, Any]]:
    """
    Search YouTube for songs (cached 10 min per query).

    Fast path: YouTube Data API v3 (200-500 ms) when a key is set; slow path:
    yt-dlp (3-8 s). Returns [] when nothing was found.

    Raises:
        SearchFailed: when the search itself could not run.
    """
    cached_results = _search_cached(query)
    if cached_results:
        return cached_results[:limit]

    results: list[dict[str, Any]] = []
    if settings.youtube_api_key:
        try:
            results = await search_via_api(query, FETCH_RESULTS, settings.youtube_api_key)
        except Exception as exc:  # noqa: BLE001 - fall back to yt-dlp
            logger.debug("API search failed, falling back to yt-dlp: %s", exc)

    if not results:
        global _logged_no_api_key
        if settings.youtube_api_key:
            logger.info("API search unavailable; falling back to yt-dlp for %r", query)
        elif not _logged_no_api_key:
            _logged_no_api_key = True
            logger.info("YOUTUBE_API_KEY not set — using yt-dlp search fallback (3-8 s)")
        try:
            results = await asyncio.to_thread(_search_sync, query, FETCH_RESULTS)
        except Exception as exc:
            logger.exception("Search failed for %r", query)
            raise SearchFailed(str(exc)) from exc
    results = rank_results(query, results)
    _store_search(query, results)
    return results[:limit]


async def show_results(
    message: Message,
    heading: str,
    results: list[dict[str, Any]],
    _: Callable[..., str],
    status: Optional[Message] = None,
    icon: str = "🔍",
) -> None:
    """
    Render a numbered, pickable result list (same UI as a text search).

    Used by the text search, voice search, /mood and recommendations.
    `status` (a "searching..." message) is edited in place when given;
    `icon` heads the list (🎤 for a spoken query).
    """
    if not results:
        if status is None or not await safe_edit(status, _("search_nothing")):
            await safe_send(message, _("search_nothing"))
        return

    token = uuid.uuid4().hex[:16]
    _cache_put(token, {"query": heading, "results": results, "page": 0, "icon": icon})
    text = _build_text(results, 0, len(results), heading, icon)
    keyboard = _build_keyboard(token, results, 0)

    if status is None or not await safe_edit(
        status, text, reply_markup=keyboard, parse_mode="HTML"
    ):
        # Status message was already gone / not editable — send a fresh one.
        if status is not None:
            await safe_delete(status)
        await safe_send(message, text, reply_markup=keyboard, parse_mode="HTML")


async def _search_background(
    message: Message, query: str, _: Callable[..., str]
) -> None:
    """Run the YouTube search and render results (FIX 2 background worker)."""
    status = await message.answer(_("search_searching"))
    try:
        results = await search_songs(query)
    except SearchFailed:
        await safe_edit(status, _("search_error"))
        return
    await show_results(message, query, results, _, status=status)


async def _safe_answer(callback: CallbackQuery, *args: Any, **kwargs: Any) -> None:
    """
    Answer a callback query, swallowing the "query is too old" error.

    REGRESSION FIX: a stale callback (user tapped an old message, or the
    bot's polling was delayed) raises TelegramBadRequest. That must never
    propagate and abort the handler — the button has already been pressed,
    the user just sees a spinner for a moment.
    """
    try:
        await callback.answer(*args, **kwargs)
    except (TelegramBadRequest, TelegramNotFound) as exc:
        logger.debug("callback.answer failed (stale query?): %s", exc)


@router.callback_query(F.data.startswith("page:"))
async def handle_page(callback: CallbackQuery, _) -> None:
    """Switch to another page of results."""
    # Answer FIRST — before any validation or parsing.
    await _safe_answer(callback)

    if not callback.data or not callback.message:
        return
    try:
        _prefix, token, page_str = callback.data.split(":", 2)
    except ValueError:
        return

    cache = _search_cache.get(token)
    if not cache:
        await safe_send(callback.message, _("session_expired"))
        return

    try:
        page = int(page_str)
    except (ValueError, TypeError):
        return

    cache["page"] = page
    text = _build_text(
        cache["results"], page, len(cache["results"]), cache["query"], cache.get("icon", "🔍")
    )
    keyboard = _build_keyboard(token, cache["results"], page)

    # Guarded edit: ignores "message to edit not found" (FIX 3).
    await safe_edit(callback.message, text, reply_markup=keyboard, parse_mode="HTML")


@router.callback_query(F.data.startswith("cancel:"))
async def handle_cancel(callback: CallbackQuery, _) -> None:
    """Delete the search message and remove the session."""
    # Answer FIRST with the toast.
    await _safe_answer(callback, _("cancelled_toast"))

    if not callback.data or not callback.message:
        return
    try:
        _prefix, token = callback.data.split(":", 1)
    except ValueError:
        return
    _search_cache.pop(token, None)
    # Guarded delete: ignores "message to delete not found" (FIX 3).
    await safe_delete(callback.message)


@router.callback_query(F.data.startswith("first:"))
async def handle_first_page(callback: CallbackQuery, _) -> None:
    """Alert: already on the first page."""
    await _safe_answer(callback, _("already_first_page"), show_alert=True)


@router.callback_query(F.data.startswith("last:"))
async def handle_last_page(callback: CallbackQuery, _) -> None:
    """Alert: already on the last page."""
    await _safe_answer(callback, _("already_last_page"), show_alert=True)


@router.callback_query(F.data.startswith("srch:"))
async def handle_pick(callback: CallbackQuery, _) -> None:
    """
    User picked a result — download it as native audio (m4a/webm) and send
    it back as AUDIO (with title, performer, duration and cover art).

    Downloads are cached by URL, so picking the same song again is instant.
    """
    # ------------------------------------------------------------------ #
    # REGRESSION FIX: answer the callback BEFORE anything else.
    #
    # Previous bug: `callback.answer()` was reached AFTER `await pending`
    # (a slow background join), so if that took >15 seconds Telegram
    # rejected the answer with "query is too old" and the handler crashed.
    # Now it is the very first await in the function, and it is wrapped in
    # `_safe_answer` so a stale query cannot abort the handler either.
    # ------------------------------------------------------------------ #
    await _safe_answer(callback)

    if not callback.data or not callback.message:
        return

    try:
        _prefix, token, num_str = callback.data.split(":", 2)
    except ValueError:
        return

    cache = _search_cache.get(token)
    if not cache:
        await safe_send(callback.message, _("session_expired"))
        return

    try:
        num = int(num_str)
    except (ValueError, TypeError):
        return

    results = cache["results"]
    if num < 1 or num > len(results):
        await safe_send(callback.message, _("bad_number"))
        return

    item = results[num - 1]
    url = item["url"]

    # --- Cache hit: resend a previously downloaded file instantly ----- #
    cached = _audio_cache.get(url)
    if cached and cached["path"].exists():
        try:
            await callback.message.answer_audio(
                audio=FSInputFile(cached["path"]),
                title=cached["title"],
                performer=cached["performer"] or None,
                duration=cached["duration"] or None,
                thumbnail=FSInputFile(cached["thumb"]) if cached["thumb"] else None,
                caption=branded("", _, "audio"),
                parse_mode="HTML",
                reply_markup=_audio_keyboard(_, _fx_token_for(cached["path"].name), await _link_ref(url, "youtube", item["title"])),
            )
        except Exception as exc:
            logger.exception("Cached send failed for %s: %s", url, exc)
            # Cached file was unusable — drop it and fall through to download.
            _evict_cached_file(_audio_cache.pop(url, None))
        else:
            return

    # Heavy download runs in the background (FIX 2).
    spawn(
        _pick_background(
            callback.message,
            item,
            url,
            user_id_of_callback(callback),
            _,
        )
    )


async def _pick_background(
    message: Message,
    item: dict[str, Any],
    url: str,
    user_id: int,
    _: Callable[..., str],
) -> None:
    """Download the picked search result and send it as audio (FIX 2)."""
    status = await send_processing_message(message)

    # FIX 7: per-user sliding-window rate limit.
    if not check_rate_limit(user_id):
        # The status message is a sticker (cannot be edited), so delete it
        # and send the notice as a fresh text message instead of trying to
        # edit the sticker (which would silently fail).
        await safe_delete(status)
        await safe_send(message, _("too_many_downloads"))
        return

    try:
        async with user_download_gate(user_id):
            ok = await _pick_work(message, item, url, status, _)
            await _record_pick(user_id, url, ok)
    except Exception:  # noqa: BLE001 - absolute safety net
        logger.exception("Background pick failed for %s", url)
        if not await safe_edit(status, _("error_generic")):
            await safe_send(message, _("error_generic"))
        await safe_delete(status)


async def _mark_user_blocked(message: Message) -> None:
    """Best-effort: remember that this user blocked the bot."""
    try:
        uid = user_id_of(message)
        if not uid:
            return
        async with AsyncSessionLocal() as session:
            await crud.set_user_blocked(session, uid)
        logger.info("Marked user %s as blocked (search flow)", uid)
    except Exception:  # noqa: BLE001 - bookkeeping must never break the flow
        logger.debug("Could not mark user blocked", exc_info=True)


async def _pick_work(
    message: Message,
    item: dict[str, Any],
    url: str,
    status: Message,
    _: Callable[..., str],
) -> bool:
    # Id for the "🎬 Videosini olish" button under the sent audio.
    ref_id = await _link_ref(url, "youtube", item.get("title"))

    # --- DB cache: this exact pick was sent before -> resend the file_id -- #
    try:
        db_file_id: Optional[str] = None
        db_cache_id: int = 0
        async with AsyncSessionLocal() as session:
            db_cached = await crud.get_cached_media(session, url, "audio")
            if db_cached is not None:
                db_file_id = db_cached.file_id
                db_cache_id = db_cached.id
        if db_file_id:
            try:
                await message.answer_audio(
                    db_file_id,
                    caption=branded("", _, "audio"),
                    reply_markup=_audio_keyboard(_, _cached_fx_token(db_cache_id), ref_id),
                )
                await safe_delete(status)
                return True
            except Exception as exc:  # noqa: BLE001 - stale file_id -> download
                logger.debug("DB cache resend failed for %s: %s", url, exc)
    except Exception:  # noqa: BLE001 - cache lookup is best-effort
        logger.debug("DB cache lookup failed for %s", url, exc_info=True)

    # --- Fast path: cobalt / Piped / Invidious (direct audio) ----------- #
    if settings.fast_stream_enabled or settings.cobalt_enabled:
        vid = extract_youtube_video_id(url)
        if vid:
            fast: Optional[fast_stream.DirectAudio] = None
            try:
                fast = await fast_stream.resolve_audio_stream(
                    vid,
                    youtube_url=url,
                    cobalt_instances=(
                        settings.cobalt_instance_list()
                        if settings.cobalt_enabled
                        else ()
                    ),
                    piped=(
                        settings.piped_instance_list()
                        if settings.fast_stream_enabled
                        else ()
                    ),
                    invidious=(
                        settings.invidious_instance_list()
                        if settings.fast_stream_enabled
                        else ()
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - never break the pick
                logger.debug("Fast stream resolve failed for %s: %s", vid, exc)
            if fast is not None:
                try:
                    audio_path = await fast_stream.download_direct_audio(
                        fast,
                        settings.download_path
                        / f"fast_{vid}_{uuid.uuid4().hex[:8]}.m4a",
                        max_bytes=settings.max_file_size_bytes,
                    )
                    title = (
                        fast.title or item["title"] or "Audio"
                    ).rstrip(" |·-—•").strip()
                    for prefix in ("Video, ", "Video ", "VIDEO, ", "VIDEO "):
                        if title.startswith(prefix):
                            title = title[len(prefix):].strip()
                            break
                    title = title[:64]
                    performer = (item.get("uploader") or "")[:64]
                    duration = int(fast.duration or item.get("duration") or 0)

                    sent = await message.answer_audio(
                        audio=FSInputFile(audio_path),
                        title=title,
                        performer=performer or None,
                        duration=duration or None,
                        caption=branded("", _, "audio"),
                        reply_markup=_audio_keyboard(_, _fx_token_for(audio_path.name), ref_id),
                    )
                    await safe_delete(status)

                    _store_audio_cache(url, {
                        "path": audio_path,
                        "thumb": None,
                        "title": title,
                        "performer": performer,
                        "duration": duration,
                    })
                    await _save_media_cache(url, title, sent)
                    return True
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Fast stream download failed (%s), falling back to yt-dlp",
                        exc,
                    )
    else:
        logger.info(
            "Fast path disabled (FAST_STREAM_ENABLED=false, COBALT_ENABLED=false)"
        )

    try:
        result = await downloader.download(
            url,
            platform="youtube",
            as_audio=True,
            friendly_name=item["title"],
        )
    except DownloadError as exc:
        await safe_delete(status)
        await safe_send(message, _(exc.key))
        return False
    except Exception:
        logger.exception("Download failed for %s", url)
        await safe_delete(status)
        await safe_send(message, _("unexpected_error"))
        return False

    # --- Send the audio with proper metadata ------------------------- #
    audio_path = result.file_path

    # Look for the downloaded cover art (yt-dlp saves it next to the audio)
    thumb_path = None
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        candidate = audio_path.with_suffix(ext)
        if candidate.exists():
            thumb_path = candidate
            break

    # Title & performer (trim to Telegram's 64-char limits)
    title = (item["title"] or result.title or "Audio").rstrip(" |·-—•").strip()
    # Strip YouTube's own "Video," prefix that some uploaders add.
    for prefix in ("Video, ", "Video ", "VIDEO, ", "VIDEO "):
        if title.startswith(prefix):
            title = title[len(prefix):].strip()
            break
    title = title[:64]
    performer = (item.get("uploader") or result.performer or "")[:64]

    # Duration: search metadata, then the download, then ffprobe.
    duration = int(item.get("duration") or result.duration or 0)
    if duration <= 0:
        try:
            from services.audio_utils import get_duration

            duration = int(await get_duration(audio_path))
        except Exception:  # noqa: BLE001 - duration is best-effort
            duration = 0

    sent: Optional[Message] = None
    sent_ok = False
    try:
        sent = await message.answer_audio(
            audio=FSInputFile(audio_path),
            title=title,
            performer=performer or None,
            duration=duration or None,
            thumbnail=FSInputFile(thumb_path) if thumb_path else None,
            caption=branded("", _, "audio"),
            parse_mode="HTML",
            reply_markup=_audio_keyboard(_, _fx_token_for(audio_path.name), ref_id),
        )
        sent_ok = True
        await safe_delete(status)
    except TelegramForbiddenError:
        # The user blocked the bot. Log one short warning instead of a full
        # traceback, remember the block, and stop without retrying.
        logger.warning("User blocked the bot in search flow")
        await safe_delete(status)
        await _mark_user_blocked(message)
        # Nothing was delivered, so drop the cached entry and the files.
        _evict_cached_file(_audio_cache.pop(url, None))
        await downloader.cleanup(
            [result.file_path, *result.extra_files]
            + ([thumb_path] if thumb_path else [])
        )
        return False
    except Exception as exc:
        logger.exception("Failed to send audio: %s", exc)
        await safe_delete(status)
        await safe_send(message, _("send_failed"))

    # --- Store in the cache so a repeat pick is instant ---------------- #
    if sent_ok:
        _store_audio_cache(url, {
            "path": audio_path,
            "thumb": thumb_path,
            "title": title,
            "performer": performer,
            "duration": duration,
        })
        # Persistent (DB-backed) cache: a repeat pick resends the file_id
        # instantly, even after a restart or an in-memory eviction.
        await _save_media_cache(url, title, sent)

    # Cleanup: only delete files that are NOT cached.
    cleanup_files: list[Any] = []
    if url not in _audio_cache:
        cleanup_files = [result.file_path] + list(result.extra_files)
        if thumb_path:
            cleanup_files.append(thumb_path)
    await downloader.cleanup(cleanup_files)
    return sent_ok


async def _record_pick(user_id: int, url: str, ok: bool) -> None:
    """Log the pick in the downloads table (history + /top statistics)."""
    if not user_id:
        return
    try:
        async with AsyncSessionLocal() as session:
            row = await crud.create_download(
                session, user_id, url, platform="youtube", content_type="audio"
            )
            await crud.finish_download(
                session, row.id, status="done" if ok else "failed"
            )
    except Exception:  # noqa: BLE001 - bookkeeping must never break the flow
        logger.debug("Could not record search pick for %s", url, exc_info=True)


async def _save_media_cache(
    url: str, caption: str, sent: Optional[Message]
) -> None:
    """Persist the sent audio file_id so other flows can reuse it."""
    if sent is None or getattr(sent, "audio", None) is None:
        return
    try:
        async with AsyncSessionLocal() as session:
            await crud.save_cached_media(
                session,
                url,
                "youtube",
                "audio",
                sent.audio.file_id,
                sent.audio.file_size,
                caption,
            )
    except Exception:  # noqa: BLE001 - cache save is best-effort
        logger.debug("media_cache save failed for %s", url, exc_info=True)


__all__ = ["router", "search_songs", "show_results", "SearchFailed"]