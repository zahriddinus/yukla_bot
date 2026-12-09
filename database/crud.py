"""
database/crud.py — all database operations (create / read / update).

Every function is fully asynchronous and takes its own session,
so handlers can control transaction boundaries.
"""

from __future__ import annotations

import hashlib
import secrets
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database.models import (
    BotState,
    ChartSubscriber,
    Download,
    History,
    LinkRef,
    MediaCache,
    PlaylistShare,
    QuizScore,
    SavedSong,
    User,
)

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    """Timezone-aware UTC timestamp (used for every timestamp comparison)."""
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Users
# --------------------------------------------------------------------------- #
async def get_user(session: AsyncSession, user_id: int) -> Optional[User]:
    """Return a User row by Telegram id, or None if it does not exist."""
    result = await session.execute(select(User).where(User.user_id == user_id))
    return result.scalar_one_or_none()


async def get_or_create_user(
    session: AsyncSession,
    user_id: int,
    username: Optional[str] = None,
    full_name: Optional[str] = None,
    is_bot: bool = False,
) -> tuple[User, bool]:
    """
    Fetch a user, creating a new record on first visit.

    Returns a ``(user, is_new)`` tuple. ``is_new`` is True only when this
    call inserted the row, so callers can send a one-time admin notification.

    The first user ever registered automatically becomes the admin
    if their id matches ADMIN_ID from .env.

    BUG 2: never call ``session.add(User(...))`` unconditionally. A bare
    INSERT on every message is what produced duplicate / fake users when the
    database had no UNIQUE constraint on ``user_id``. We now SELECT first and
    only INSERT when the row is missing; a concurrent INSERT race is caught
    through the UNIQUE constraint and resolved by re-selecting.
    """
    user = await get_user(session, user_id)
    if user is None:
        role = "admin" if user_id == settings.admin_id else "user"
        now = _utcnow()
        user = User(
            user_id=user_id,
            username=username,
            full_name=full_name,
            language=settings.default_language,
            role=role,
            is_bot=bool(is_bot),
            created_at=now,
            last_seen=now,
            updated_at=now,
        )
        session.add(user)
        try:
            await session.commit()
        except IntegrityError:
            # Another update inserted the same user_id concurrently.
            await session.rollback()
            existing = await get_user(session, user_id)
            if existing is None:
                raise
            return existing, False
        await session.refresh(user)
        return user, True

    # Existing user: refresh profile data and last_seen on every visit.
    changed = False
    if username and user.username != username:
        user.username = username
        changed = True
    if full_name and user.full_name != full_name:
        user.full_name = full_name
        changed = True
    if is_bot and not user.is_bot:
        user.is_bot = True
        changed = True
    # Promote the configured admin id if it changed later
    if user_id == settings.admin_id and user.role != "admin":
        user.role = "admin"
        changed = True
    # Always persist the "last seen" timestamp.
    user.last_seen = _utcnow()
    changed = True
    if changed:
        await session.commit()
    return user, False


async def set_language(session: AsyncSession, user_id: int, language: str) -> bool:
    """Update the user's language (marks the user as onboarded)."""
    if language not in settings.supported_languages:
        return False
    await session.execute(
        update(User)
        .where(User.user_id == user_id)
        .values(language=language, onboarded=1)
    )
    await session.commit()
    return True


async def set_banned(session: AsyncSession, user_id: int, banned: bool) -> None:
    """Ban or unban a user (used by the admin panel)."""
    await session.execute(
        update(User).where(User.user_id == user_id).values(is_banned=1 if banned else 0)
    )
    await session.commit()


async def is_banned(session: AsyncSession, user_id: int) -> bool:
    """Check whether a user is banned."""
    user = await get_user(session, user_id)
    return bool(user and user.is_banned)


async def set_user_blocked(
    session: AsyncSession, user_id: int, blocked: bool = True
) -> None:
    """
    Record that the user blocked the bot (or deleted their account).

    Telegram returns TelegramForbiddenError ("bot was blocked by the user")
    when we try to message them. Marking the row lets the middleware skip
    future updates for that user instead of repeatedly failing to reply.
    """
    await session.execute(
        update(User)
        .where(User.user_id == user_id)
        .values(is_blocked=1 if blocked else 0, is_active=0 if blocked else 1)
    )
    await session.commit()


async def is_blocked(session: AsyncSession, user_id: int) -> bool:
    """True when the user is known to have blocked the bot."""
    user = await get_user(session, user_id)
    return bool(user and user.is_blocked)


async def count_users(session: AsyncSession) -> int:
    """Total number of registered *real* users (bots excluded)."""
    result = await session.execute(
        select(func.count(User.user_id)).where(User.is_bot.is_(False))
    )
    return int(result.scalar_one())


async def list_users(session: AsyncSession, limit: int = 100) -> Sequence[User]:
    """Return the most recent real users (for broadcast / admin panel)."""
    result = await session.execute(
        select(User)
        .where(User.is_bot.is_(False))
        .order_by(User.created_at.desc(), User.user_id.desc())
        .limit(limit)
    )
    return result.scalars().all()


async def get_users_paginated(
    session: AsyncSession, page: int = 1, per_page: int = 30
) -> Sequence[User]:
    """
    Return a slice of real users using offset and limit, newest first.

    Args:
        session: Active database session.
        page: 1-based page number.
        per_page: Number of users per page (default 30).
    """
    offset = max(0, page - 1) * per_page
    result = await session.execute(
        select(User)
        .where(User.is_bot.is_(False))
        .order_by(User.created_at.desc(), User.user_id.desc())
        .offset(offset)
        .limit(per_page)
    )
    return result.scalars().all()


# --------------------------------------------------------------------------- #
# Downloads
# --------------------------------------------------------------------------- #
async def _ensure_user(session: AsyncSession, user_id: int) -> None:
    """
    Guarantee that a row exists in `users` for `user_id`.

    The `downloads.user_id` and `history.user_id` columns have a foreign
    key constraint pointing to `users.user_id`. If the `user_check`
    middleware could not create the user earlier (for example because the
    database was momentarily locked), inserting a child row raises
    `sqlite3.IntegrityError: FOREIGN KEY constraint failed`.

    Calling `get_or_create_user` is a cheap no-op for users that already
    exist (a single SELECT), so nothing is overwritten or lost. It is reused
    here instead of duplicating the user-creation logic.
    """
    await get_or_create_user(session, user_id)


async def create_download(
    session: AsyncSession,
    user_id: int,
    url: str,
    platform: str = "other",
    content_type: str = "video",
) -> Download:
    """Insert a new download record in `pending` state and return it."""
    # Satisfy the foreign key on downloads.user_id before inserting.
    await _ensure_user(session, user_id)
    row = Download(
        user_id=user_id, url=url, platform=platform, content_type=content_type
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def finish_download(
    session: AsyncSession,
    download_id: int,
    status: str,
    file_path: Optional[str] = None,
    file_size: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    """Mark a download as `done` or `failed` and store its result."""
    await session.execute(
        update(Download)
        .where(Download.id == download_id)
        .values(
            status=status,
            file_path=file_path,
            file_size=file_size,
            error=error,
        )
    )
    await session.commit()


async def count_downloads(session: AsyncSession, user_id: Optional[int] = None) -> int:
    """Count downloads, optionally filtered by a single user."""
    query = select(func.count(Download.id))
    if user_id is not None:
        query = query.where(Download.user_id == user_id)
    result = await session.execute(query)
    return int(result.scalar_one())


async def recent_downloads(
    session: AsyncSession, user_id: int, limit: int = 10
) -> Sequence[Download]:
    """Last `limit` downloads of a user (history menu)."""
    result = await session.execute(
        select(Download)
        .where(Download.user_id == user_id)
        .order_by(Download.created_at.desc())
        .limit(limit)
    )
    return result.scalars().all()


# --------------------------------------------------------------------------- #
# History (Shazam)
# --------------------------------------------------------------------------- #
async def add_history(
    session: AsyncSession,
    user_id: int,
    title: Optional[str],
    artist: Optional[str],
    source: str = "voice",
    links: Optional[dict[str, str]] = None,
) -> History:
    """Save a recognition result to the user's history."""
    # Satisfy the foreign key on history.user_id before inserting.
    await _ensure_user(session, user_id)
    row = History(
        user_id=user_id,
        title=title,
        artist=artist,
        source=source,
        links=json.dumps(links, ensure_ascii=False) if links else None,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def recent_history(
    session: AsyncSession, user_id: int, limit: int = 10
) -> Sequence[History]:
    """Last `limit` recognition results of a user."""
    result = await session.execute(
        select(History)
        .where(History.user_id == user_id)
        .order_by(History.created_at.desc())
        .limit(limit)
    )
    return result.scalars().all()


async def get_platform_stats(session: AsyncSession) -> dict[str, int]:
    """Count downloads grouped by platform (e.g. YouTube, Instagram, TikTok)."""
    result = await session.execute(
        select(Download.platform, func.count(Download.id))
        .group_by(Download.platform)
    )
    return {str(platform): int(count) for platform, count in result.all() if platform}


async def get_stats(session: AsyncSession) -> dict[str, Any]:
    """
    Aggregate statistics used by the admin panel.

    BUG 6: all 24-hour cutoffs use timezone-aware UTC, matching the values
    written by the rest of the codebase. Bots are never counted.
    """
    users = await count_users(session)
    active_users = (
        await session.execute(
            select(func.count(User.user_id)).where(
                User.is_active == 1, User.is_bot.is_(False)
            )
        )
    ).scalar_one()
    downloads = await count_downloads(session)
    recognized = (
        await session.execute(select(func.count(History.id)))
    ).scalar_one()
    banned = (
        await session.execute(
            select(func.count(User.user_id)).where(
                User.is_banned == 1, User.is_bot.is_(False)
            )
        )
    ).scalar_one()
    # 24-hour cutoff, timezone-aware UTC.
    since = _utcnow() - timedelta(hours=24)
    new_today = (
        await session.execute(
            select(func.count(User.user_id)).where(
                User.created_at >= since, User.is_bot.is_(False)
            )
        )
    ).scalar_one()
    new_downloads = (
        await session.execute(
            select(func.count(Download.id)).where(Download.created_at >= since)
        )
    ).scalar_one()

    # Platform breakdown stats
    platforms = await get_platform_stats(session)

    return {
        "users": int(users),
        "active_users": int(active_users),
        "downloads": int(downloads),
        "downloads_today": int(new_downloads),
        "recognized": int(recognized),
        "banned": int(banned),
        "new_today": int(new_today),
        "platforms": platforms,
    }


# --------------------------------------------------------------------------- #
# Saved songs (user playlist)
# --------------------------------------------------------------------------- #
async def is_song_saved(session: AsyncSession, user_id: int, title: str, artist: str) -> bool:
    """Check whether the user already saved this song."""
    result = await session.execute(
        select(func.count(SavedSong.id))
        .where(
            SavedSong.user_id == user_id,
            SavedSong.title == title,
            SavedSong.artist == artist,
        )
    )
    return int(result.scalar_one()) > 0


async def save_song(
    session: AsyncSession,
    user_id: int,
    title: str,
    artist: str,
    spotify_url: Optional[str] = None,
    youtube_url: Optional[str] = None,
    image_url: Optional[str] = None,
) -> Optional[SavedSong]:
    """Save a song to the user's playlist (idempotent)."""
    if await is_song_saved(session, user_id, title, artist):
        return None
    # Satisfy the foreign key before inserting.
    await _ensure_user(session, user_id)
    row = SavedSong(
        user_id=user_id,
        title=title,
        artist=artist,
        spotify_url=spotify_url,
        youtube_url=youtube_url,
        image_url=image_url,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def get_saved_songs(
    session: AsyncSession, user_id: int, limit: int = 50
) -> Sequence[SavedSong]:
    """Return the user's saved songs, newest first."""
    result = await session.execute(
        select(SavedSong)
        .where(SavedSong.user_id == user_id)
        .order_by(SavedSong.saved_at.desc())
        .limit(limit)
    )
    return result.scalars().all()


async def count_saved_songs(session: AsyncSession, user_id: int) -> int:
    """Count the user's saved songs."""
    result = await session.execute(
        select(func.count(SavedSong.id)).where(SavedSong.user_id == user_id)
    )
    return int(result.scalar_one())


async def delete_saved_song(
    session: AsyncSession, user_id: int, title: str, artist: str
) -> bool:
    """Remove a song from the user's playlist. Returns True if a row was deleted."""
    result = await session.execute(
        delete(SavedSong).where(
            SavedSong.user_id == user_id,
            SavedSong.title == title,
            SavedSong.artist == artist,
        )
    )
    await session.commit()
    return bool(result.rowcount)


# --------------------------------------------------------------------------- #
# Charts (/top, /new) — built from the bot's own data
# --------------------------------------------------------------------------- #
async def _audio_titles(
    session: AsyncSession, url_hashes: list[str]
) -> dict[str, tuple[str, str]]:
    """Map url_hash -> (url, title) using the newest audio media_cache row."""
    if not url_hashes:
        return {}
    result = await session.execute(
        select(MediaCache.url_hash, MediaCache.url, MediaCache.caption)
        .where(
            MediaCache.url_hash.in_(url_hashes),
            MediaCache.media_type == "audio",
        )
        .order_by(MediaCache.created_at.desc())
    )
    titles: dict[str, tuple[str, str]] = {}
    for url_hash, url, caption in result.all():
        if url_hash not in titles and caption:
            titles[url_hash] = (url, caption)
    return titles


async def top_audio(
    session: AsyncSession, days: int = 7, limit: int = 10
) -> list[tuple[str, str, int]]:
    """
    Most-downloaded YouTube audio of the last `days` days.

    Returns [(url, title, count), ...]. Equivalent links (tracking params,
    timestamps) are merged via `hash_url`; entries without a known title are
    skipped.
    """
    since = _utcnow() - timedelta(days=days)
    result = await session.execute(
        select(Download.url, func.count(Download.id))
        .where(
            Download.content_type == "audio",
            Download.platform == "youtube",
            Download.status != "failed",
            Download.created_at >= since,
        )
        .group_by(Download.url)
        .order_by(func.count(Download.id).desc())
        .limit(500)
    )
    counts: dict[str, int] = {}
    for url, n in result.all():
        key = hash_url(url)
        counts[key] = counts.get(key, 0) + int(n)

    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    titles = await _audio_titles(session, [h for h, _n in ranked[: limit * 3]])
    out: list[tuple[str, str, int]] = []
    for url_hash, n in ranked:
        if url_hash in titles:
            url, title = titles[url_hash]
            out.append((url, title, n))
            if len(out) >= limit:
                break
    return out


async def newest_audio(
    session: AsyncSession, limit: int = 10
) -> list[tuple[str, str]]:
    """Songs most recently added to the bot (first time downloaded). [(url, title)]"""
    result = await session.execute(
        select(MediaCache.url_hash, MediaCache.url, MediaCache.caption)
        .where(
            MediaCache.media_type == "audio",
            MediaCache.platform == "youtube",
            MediaCache.caption.is_not(None),
        )
        .order_by(MediaCache.created_at.desc())
        .limit(limit * 5)
    )
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for url_hash, url, caption in result.all():
        if url_hash in seen or not caption:
            continue
        seen.add(url_hash)
        out.append((url, caption))
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- #
# MediaCache
# --------------------------------------------------------------------------- #
# Query parameters that yt-dlp / sharing buttons add but that do NOT change
# which media the URL points to. They are dropped before hashing so two links
# to the same video (shared through different apps) hit the same cache row.
# `t` / `start` are playback-position markers (same video, different offset).
_VOLATILE_QUERY_PARAMS: frozenset[str] = frozenset(
    {"si", "feature", "pp", "ab_channel", "_ga", "_gl", "t", "start",
     # Instagram share-sheet tracking ("?igsh=..."), different on every share
     "igsh", "igshid", "utm_source"}
)


def _is_volatile_param(key: str) -> bool:
    """True for tracking params (utm_*, si, feature, ...) that can be dropped."""
    lowered = key.lower()
    return lowered.startswith("utm_") or lowered in _VOLATILE_QUERY_PARAMS


def _normalize_url(url: str) -> str:
    """
    Normalize a media URL so equivalent links hash to the same value.

    * trailing whitespace is stripped;
    * scheme and host are lowercased (path/query stay case-sensitive);
    * volatile tracking params are dropped;
    * the remaining query params are sorted for stability.
    """
    raw = (url or "").strip()
    if not raw:
        return ""

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path

    # No scheme/host (e.g. a bare "youtu.be/ID"): treat the whole string as
    # the path rather than silently losing it to an empty netloc.
    if not netloc:
        path = parts.path or raw

    kept: list[tuple[str, str]] = []
    dropped: list[str] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if _is_volatile_param(key):
            dropped.append(key)
        else:
            kept.append((key, value))
    kept.sort()

    if dropped:
        logger.debug(
            "hash_url: dropped volatile params %s from %s", dropped, raw
        )

    return urlunsplit((scheme, netloc, path, urlencode(kept, doseq=True), ""))


def hash_url(url: str) -> str:
    """
    Return a stable SHA-256 hash (32 hex chars) of a normalized media URL.

    The FULL URL — path AND query string — is hashed. The previous version
    stripped the query string (`split("?")[0]`), so every YouTube video
    (`.../watch?v=AAA` vs `.../watch?v=BBB`) produced the *same* hash and the
    media_cache returned the wrong file_id for a different video.
    """
    cleaned = _normalize_url(url)
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:32]


async def get_cached_media(
    session: AsyncSession, url: str, media_type: str = "video"
) -> Optional[MediaCache]:
    """Look up cached Telegram file_id by media URL and media_type."""
    url_hash = hash_url(url)
    result = await session.execute(
        select(MediaCache)
        .where(MediaCache.url_hash == url_hash, MediaCache.media_type == media_type)
        .order_by(MediaCache.created_at.desc())
    )
    return result.scalars().first()


async def get_cached_audio_map(
    session: AsyncSession, urls: Sequence[str]
) -> dict[str, MediaCache]:
    """Map each url (that has one) to its newest cached AUDIO row — one query."""
    by_hash = {hash_url(u): u for u in urls if u}
    if not by_hash:
        return {}
    result = await session.execute(
        select(MediaCache)
        .where(
            MediaCache.url_hash.in_(list(by_hash)),
            MediaCache.media_type == "audio",
        )
        .order_by(MediaCache.created_at.desc())
    )
    found: dict[str, MediaCache] = {}
    for row in result.scalars().all():
        url = by_hash.get(row.url_hash)
        if url and url not in found:
            found[url] = row
    return found


async def get_cached_media_by_id(
    session: AsyncSession, cache_id: int
) -> Optional[MediaCache]:
    """Look up cached media by its primary key."""
    result = await session.execute(
        select(MediaCache).where(MediaCache.id == cache_id)
    )
    return result.scalar_one_or_none()


async def save_cached_media(
    session: AsyncSession,
    url: str,
    platform: str,
    media_type: str,
    file_id: str,
    file_size: Optional[int] = None,
    caption: Optional[str] = None,
) -> MediaCache:
    """Save a downloadable media file_id into MediaCache."""
    url_hash = hash_url(url)
    cache_row = MediaCache(
        url_hash=url_hash,
        url=url,
        platform=platform,
        media_type=media_type,
        file_id=file_id,
        file_size=file_size,
        caption=caption,
    )
    session.add(cache_row)
    await session.commit()
    await session.refresh(cache_row)
    return cache_row


async def clear_media_cache(session: AsyncSession) -> int:
    """
    Delete all rows from the media_cache table.

    Returns the number of deleted cache entries.
    """
    result = await session.execute(delete(MediaCache))
    await session.commit()
    return int(result.rowcount or 0)


# --------------------------------------------------------------------------- #
# Playlist extras (play / share / import) and recommendation seeds
# --------------------------------------------------------------------------- #
async def get_saved_song(session: AsyncSession, song_id: int) -> Optional[SavedSong]:
    """One saved song by id (any owner — used for shared playlists too)."""
    return await session.get(SavedSong, song_id)


async def get_or_create_share_code(session: AsyncSession, user_id: int) -> str:
    """The user's playlist share code (created once, then reused)."""
    row = (
        await session.execute(select(PlaylistShare).where(PlaylistShare.user_id == user_id))
    ).scalar_one_or_none()
    if row is not None:
        return row.code
    await _ensure_user(session, user_id)
    for _attempt in range(5):
        code = secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")[:8]
        if await session.get(PlaylistShare, code) is None:
            session.add(PlaylistShare(code=code, user_id=user_id))
            await session.commit()
            return code
    raise RuntimeError("could not allocate a share code")


async def get_share_owner(session: AsyncSession, code: str) -> Optional[int]:
    """Owner user_id of a share code, or None."""
    row = await session.get(PlaylistShare, code)
    return row.user_id if row is not None else None


async def import_songs(
    session: AsyncSession, user_id: int, songs: Sequence[SavedSong]
) -> int:
    """Copy songs into the user's playlist (skips ones already saved)."""
    added = 0
    for song in songs:
        if await save_song(
            session, user_id, song.title, song.artist,
            spotify_url=song.spotify_url, youtube_url=song.youtube_url,
            image_url=song.image_url,
        ):
            added += 1
    return added


async def recent_user_audio_urls(
    session: AsyncSession, user_id: int, limit: int = 50
) -> list[str]:
    """URLs of the user's recent successful audio downloads, newest first."""
    result = await session.execute(
        select(Download.url)
        .where(
            Download.user_id == user_id,
            Download.content_type == "audio",
            Download.status != "failed",
        )
        .order_by(Download.created_at.desc())
        .limit(limit)
    )
    return list(dict.fromkeys(result.scalars().all()))


async def random_cached_audio(session: AsyncSession, limit: int = 60) -> list[MediaCache]:
    """Random YouTube audio rows with a title (quiz question pool)."""
    result = await session.execute(
        select(MediaCache)
        .where(
            MediaCache.media_type == "audio",
            MediaCache.platform == "youtube",
            MediaCache.caption.is_not(None),
        )
        .order_by(func.random())
        .limit(limit)
    )
    return list(result.scalars().all())


# --------------------------------------------------------------------------- #
# Weekly chart subscription + bot state
# --------------------------------------------------------------------------- #
async def is_chart_subscriber(session: AsyncSession, user_id: int) -> bool:
    return await session.get(ChartSubscriber, user_id) is not None


async def toggle_chart_subscription(session: AsyncSession, user_id: int) -> bool:
    """Flip the subscription; returns the NEW state (True = subscribed)."""
    row = await session.get(ChartSubscriber, user_id)
    if row is not None:
        await session.delete(row)
        await session.commit()
        return False
    await _ensure_user(session, user_id)
    session.add(ChartSubscriber(user_id=user_id))
    await session.commit()
    return True


async def unsubscribe_chart(session: AsyncSession, user_id: int) -> None:
    await session.execute(delete(ChartSubscriber).where(ChartSubscriber.user_id == user_id))
    await session.commit()


async def chart_subscriber_ids(session: AsyncSession) -> list[int]:
    """Subscribers who did not block the bot."""
    result = await session.execute(
        select(ChartSubscriber.user_id)
        .join(User, User.user_id == ChartSubscriber.user_id)
        .where(User.is_blocked == 0, User.is_banned == 0)
    )
    return list(result.scalars().all())


async def get_state(session: AsyncSession, key: str) -> Optional[str]:
    row = await session.get(BotState, key)
    return row.value if row is not None else None


async def set_state(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(BotState, key)
    if row is None:
        session.add(BotState(key=key, value=value))
    else:
        row.value = value
    await session.commit()


# --------------------------------------------------------------------------- #
# Quiz scores
# --------------------------------------------------------------------------- #
async def add_quiz_point(session: AsyncSession, chat_id: int, user_id: int, name: str) -> int:
    """+1 point; returns the user's new total in this chat."""
    row = await session.get(QuizScore, (chat_id, user_id))
    if row is None:
        row = QuizScore(chat_id=chat_id, user_id=user_id, name=name[:255], points=0)
        session.add(row)
    row.points = (row.points or 0) + 1
    row.name = name[:255] or row.name
    await session.commit()
    return int(row.points)


async def quiz_leaderboard(session: AsyncSession, chat_id: int, limit: int = 10) -> list[QuizScore]:
    result = await session.execute(
        select(QuizScore)
        .where(QuizScore.chat_id == chat_id)
        .order_by(QuizScore.points.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


# --------------------------------------------------------------------------- #
# Link refs (audio <-> video switch buttons)
# --------------------------------------------------------------------------- #
async def get_or_create_link_ref(
    session: AsyncSession, url: str, platform: str, title: Optional[str] = None
) -> int:
    """Stable small id for `url` (equivalent links share one id)."""
    url_hash = hash_url(url)
    row = (
        await session.execute(select(LinkRef).where(LinkRef.url_hash == url_hash))
    ).scalar_one_or_none()
    if row is not None:
        if title and not row.title:
            row.title = title
            await session.commit()
        return row.id
    row = LinkRef(url_hash=url_hash, url=url, platform=platform, title=title or None)
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:  # created concurrently by another task
        await session.rollback()
        row = (
            await session.execute(select(LinkRef).where(LinkRef.url_hash == url_hash))
        ).scalar_one()
        return row.id
    await session.refresh(row)
    return row.id


async def get_link_ref(session: AsyncSession, ref_id: int) -> Optional[LinkRef]:
    return await session.get(LinkRef, ref_id)


# --------------------------------------------------------------------------- #
# Self-check (run: python -m database.crud)
# --------------------------------------------------------------------------- #
if __name__ == "__main__":  # pragma: no cover - manual smoke test
    a = hash_url("https://youtube.com/watch?v=AAA")
    b = hash_url("https://youtube.com/watch?v=BBB")
    c = hash_url("https://youtube.com/watch?v=AAA&si=xyz")
    d = hash_url("https://youtube.com/watch?v=AAA")
    e = hash_url("https://youtube.com/watch?a=1&b=2")
    f = hash_url("https://youtube.com/watch?b=2&a=1")
    g = hash_url("HTTPS://YouTube.com/watch?v=AAA")
    h = hash_url("https://youtube.com/watch?v=AAA&t=30")
    i = hash_url("https://youtube.com/watch?v=AAA&t=60s")
    j = hash_url("https://youtube.com/watch?v=AAA&start=30")
    assert a != b, "different videos must hash differently"
    assert c == d, "volatile params (si) must be ignored"
    assert e == f, "query param order must not matter"
    assert g == d, "scheme/host case must be normalized"
    assert h == d, "timestamp t= must be ignored"
    assert i == d, "timestamp t=30s must be ignored"
    assert j == d, "timestamp start= must be ignored"
    print("hash_url self-check OK")

