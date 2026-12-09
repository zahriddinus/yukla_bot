"""
database/analytics.py — read-only statistics for the admin panel.

Everything here is derived from tables the bot already fills:
users (created_at, last_seen, language, is_blocked/is_banned), downloads,
history (Shazam), saved_songs, quiz_scores, chart_subscribers,
playlist_shares and media_cache (titles). Works on SQLite and PostgreSQL.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.crud import hash_url
from database.models import (
    ChartSubscriber,
    Download,
    History,
    MediaCache,
    PlaylistShare,
    QuizScore,
    SavedSong,
    User,
)

# Admin-facing times are shown in Tashkent time.
TASHKENT = timezone(timedelta(hours=5))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_local(value: Optional[datetime]) -> Optional[datetime]:
    """DB timestamp (UTC; naive on SQLite) -> Tashkent time."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(TASHKENT)


def _real_users():
    return User.is_bot.is_(False)


async def _scalar(session: AsyncSession, stmt: Any) -> int:
    return int((await session.execute(stmt)).scalar() or 0)


# --------------------------------------------------------------------------- #
# Activity & growth
# --------------------------------------------------------------------------- #
@dataclass
class Activity:
    total: int
    blocked: int
    banned: int
    active: dict[int, int]            # days -> users seen in the last N days
    new: dict[int, int]               # days -> users joined in the last N days
    languages: list[tuple[str, int]]
    days: list[tuple[date, int, int]]  # (day, new users, downloads), oldest first
    downloads_7d: int
    failed_7d: int


async def activity(session: AsyncSession, days: int = 7) -> Activity:
    now = _utcnow()
    total = await _scalar(session, select(func.count(User.user_id)).where(_real_users()))
    blocked = await _scalar(session, select(func.count(User.user_id)).where(_real_users(), User.is_blocked == 1))
    banned = await _scalar(session, select(func.count(User.user_id)).where(_real_users(), User.is_banned == 1))

    active, new = {}, {}
    for n in (1, 7, 30):
        since = now - timedelta(days=n)
        active[n] = await _scalar(session, select(func.count(User.user_id)).where(_real_users(), User.last_seen >= since))
        new[n] = await _scalar(session, select(func.count(User.user_id)).where(_real_users(), User.created_at >= since))

    langs = (
        await session.execute(
            select(User.language, func.count(User.user_id))
            .where(_real_users())
            .group_by(User.language)
            .order_by(func.count(User.user_id).desc())
        )
    ).all()

    # Per-day series (in UTC days — close enough for a trend line).
    since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    day_users = dict(
        (await session.execute(
            select(func.date(User.created_at), func.count(User.user_id))
            .where(_real_users(), User.created_at >= since)
            .group_by(func.date(User.created_at))
        )).all()
    )
    day_dls = dict(
        (await session.execute(
            select(func.date(Download.created_at), func.count(Download.id))
            .where(Download.created_at >= since)
            .group_by(func.date(Download.created_at))
        )).all()
    )

    def _key(d: Any) -> date:
        return d if isinstance(d, date) else datetime.strptime(str(d)[:10], "%Y-%m-%d").date()

    day_users = {_key(k): v for k, v in day_users.items() if k is not None}
    day_dls = {_key(k): v for k, v in day_dls.items() if k is not None}
    series = []
    for i in range(days):
        d = (since + timedelta(days=i)).date()
        series.append((d, int(day_users.get(d, 0)), int(day_dls.get(d, 0))))

    week = now - timedelta(days=7)
    downloads_7d = await _scalar(session, select(func.count(Download.id)).where(Download.created_at >= week))
    failed_7d = await _scalar(
        session, select(func.count(Download.id)).where(Download.created_at >= week, Download.status == "failed")
    )
    return Activity(
        total=total, blocked=blocked, banned=banned, active=active, new=new,
        languages=[(lang or "?", int(n)) for lang, n in langs],
        days=series, downloads_7d=downloads_7d, failed_7d=failed_7d,
    )


# --------------------------------------------------------------------------- #
# Tops
# --------------------------------------------------------------------------- #
async def _titles(session: AsyncSession, urls: Sequence[str]) -> dict[str, str]:
    """url -> newest cached title (any media type)."""
    by_hash = {hash_url(u): u for u in urls if u}
    if not by_hash:
        return {}
    rows = (
        await session.execute(
            select(MediaCache.url_hash, MediaCache.caption)
            .where(MediaCache.url_hash.in_(list(by_hash)), MediaCache.caption.is_not(None))
            .order_by(MediaCache.created_at.desc())
        )
    ).all()
    out: dict[str, str] = {}
    for h, caption in rows:
        url = by_hash.get(h)
        if url and url not in out and caption:
            out[url] = caption
    return out


async def top_users(session: AsyncSession, days: int = 30, limit: int = 10) -> list[tuple[User, int]]:
    since = _utcnow() - timedelta(days=days)
    rows = (
        await session.execute(
            select(Download.user_id, func.count(Download.id).label("n"))
            .where(Download.created_at >= since, Download.status != "failed")
            .group_by(Download.user_id)
            .order_by(func.count(Download.id).desc())
            .limit(limit + 5)
        )
    ).all()
    out = []
    for uid, n in rows:
        user = await session.get(User, uid)
        # Rows without a name were created for the bot itself by an old bug
        # (button downloads were logged under the bot's id) — not real people.
        if user is not None and (user.full_name or user.username):
            out.append((user, int(n)))
    return out[:limit]


async def top_media(session: AsyncSession, days: int = 30, limit: int = 10) -> list[tuple[str, str, str, int]]:
    """[(url, title, platform, count)] — equivalent links merged."""
    since = _utcnow() - timedelta(days=days)
    rows = (
        await session.execute(
            select(Download.url, Download.platform, func.count(Download.id))
            .where(Download.created_at >= since, Download.status != "failed")
            .group_by(Download.url, Download.platform)
            .order_by(func.count(Download.id).desc())
            .limit(500)
        )
    ).all()
    merged: dict[str, list[Any]] = {}
    for url, platform, n in rows:
        key = hash_url(url)
        if key in merged:
            merged[key][2] += int(n)
        else:
            merged[key] = [url, platform, int(n)]
    ranked = sorted(merged.values(), key=lambda r: r[2], reverse=True)[:limit]
    titles = await _titles(session, [r[0] for r in ranked])
    return [(url, titles.get(url, ""), platform, n) for url, platform, n in ranked]


@dataclass
class Usage:
    by_type: list[tuple[str, int]]
    by_platform: list[tuple[str, int]]
    shazam: int
    shazam_users: int
    saved_songs: int
    playlist_users: int
    playlist_shares: int
    quiz_points: int
    quiz_players: int
    chart_subscribers: int


async def feature_usage(session: AsyncSession, days: int = 30) -> Usage:
    since = _utcnow() - timedelta(days=days)
    ok = [Download.created_at >= since, Download.status != "failed"]
    by_type = (
        await session.execute(
            select(Download.content_type, func.count(Download.id)).where(*ok)
            .group_by(Download.content_type).order_by(func.count(Download.id).desc())
        )
    ).all()
    by_platform = (
        await session.execute(
            select(Download.platform, func.count(Download.id)).where(*ok)
            .group_by(Download.platform).order_by(func.count(Download.id).desc())
        )
    ).all()
    return Usage(
        by_type=[(t or "?", int(n)) for t, n in by_type],
        by_platform=[(p or "?", int(n)) for p, n in by_platform],
        shazam=await _scalar(session, select(func.count(History.id)).where(History.created_at >= since)),
        shazam_users=await _scalar(session, select(func.count(func.distinct(History.user_id))).where(History.created_at >= since)),
        saved_songs=await _scalar(session, select(func.count(SavedSong.id))),
        playlist_users=await _scalar(session, select(func.count(func.distinct(SavedSong.user_id)))),
        playlist_shares=await _scalar(session, select(func.count(PlaylistShare.code))),
        quiz_points=await _scalar(session, select(func.coalesce(func.sum(QuizScore.points), 0))),
        quiz_players=await _scalar(session, select(func.count(func.distinct(QuizScore.user_id)))),
        chart_subscribers=await _scalar(session, select(func.count(ChartSubscriber.user_id))),
    )


# --------------------------------------------------------------------------- #
# One user
# --------------------------------------------------------------------------- #
async def find_users(session: AsyncSession, query: str, limit: int = 8) -> list[User]:
    """By numeric id, @username, or part of the name / username."""
    q = query.strip()
    if q.lstrip("-").isdigit():
        user = await session.get(User, int(q))
        return [user] if user is not None else []
    needle = f"%{q.lstrip('@').lower()}%"
    rows = await session.execute(
        select(User)
        .where(or_(func.lower(User.username).like(needle), func.lower(User.full_name).like(needle)))
        .order_by(User.last_seen.desc())
        .limit(limit)
    )
    return list(rows.scalars().all())


@dataclass
class Profile:
    user: User
    downloads: int
    downloads_failed: int
    by_type: list[tuple[str, int]]
    recent: list[tuple[datetime, str, str, str, str]] = field(default_factory=list)  # (when, platform, type, status, title/url)
    saved: int = 0
    saved_recent: list[str] = field(default_factory=list)
    shazam: int = 0
    shazam_recent: list[str] = field(default_factory=list)
    quiz_points: int = 0
    weekly_chart: bool = False


async def user_profile(session: AsyncSession, user_id: int) -> Optional[Profile]:
    user = await session.get(User, user_id)
    if user is None:
        return None
    total = await _scalar(session, select(func.count(Download.id)).where(Download.user_id == user_id))
    failed = await _scalar(
        session, select(func.count(Download.id)).where(Download.user_id == user_id, Download.status == "failed")
    )
    by_type = (
        await session.execute(
            select(Download.content_type, func.count(Download.id))
            .where(Download.user_id == user_id, Download.status != "failed")
            .group_by(Download.content_type)
        )
    ).all()
    recent_rows = (
        await session.execute(
            select(Download).where(Download.user_id == user_id)
            .order_by(Download.created_at.desc()).limit(10)
        )
    ).scalars().all()
    titles = await _titles(session, [d.url for d in recent_rows])
    recent = [
        (d.created_at, d.platform or "?", d.content_type or "?", d.status or "?", titles.get(d.url) or d.url)
        for d in recent_rows
    ]
    saved_rows = (
        await session.execute(
            select(SavedSong).where(SavedSong.user_id == user_id).order_by(SavedSong.saved_at.desc()).limit(5)
        )
    ).scalars().all()
    hist_rows = (
        await session.execute(
            select(History).where(History.user_id == user_id).order_by(History.created_at.desc()).limit(5)
        )
    ).scalars().all()
    return Profile(
        user=user,
        downloads=total,
        downloads_failed=failed,
        by_type=[(t or "?", int(n)) for t, n in by_type],
        recent=recent,
        saved=await _scalar(session, select(func.count(SavedSong.id)).where(SavedSong.user_id == user_id)),
        saved_recent=[" — ".join(x for x in (s.artist, s.title) if x) for s in saved_rows],
        shazam=await _scalar(session, select(func.count(History.id)).where(History.user_id == user_id)),
        shazam_recent=[" — ".join(x for x in (h.artist, h.title) if x) for h in hist_rows],
        quiz_points=await _scalar(
            session, select(func.coalesce(func.sum(QuizScore.points), 0)).where(QuizScore.user_id == user_id)
        ),
        weekly_chart=(await session.get(ChartSubscriber, user_id)) is not None,
    )


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #
async def export_rows(session: AsyncSession, max_downloads: int = 50_000) -> dict[str, list[list[Any]]]:
    """Plain rows for the Excel export (first row = header keys)."""
    counts = dict(
        (await session.execute(
            select(Download.user_id, func.count(Download.id)).group_by(Download.user_id)
        )).all()
    )
    users = (await session.execute(select(User).where(_real_users()).order_by(User.created_at))).scalars().all()
    user_rows = [[
        "user_id", "full_name", "username", "language", "created_at", "last_seen",
        "downloads", "blocked", "banned",
    ]]
    for u in users:
        user_rows.append([
            u.user_id, u.full_name or "", f"@{u.username}" if u.username else "", u.language or "",
            to_local(u.created_at), to_local(u.last_seen), int(counts.get(u.user_id, 0)),
            bool(u.is_blocked), bool(u.is_banned),
        ])
    dls = (
        await session.execute(select(Download).order_by(Download.created_at.desc()).limit(max_downloads))
    ).scalars().all()
    titles = await _titles(session, list({d.url for d in dls}))
    names = {u.user_id: (u.full_name or (f"@{u.username}" if u.username else "")) for u in users}
    dl_rows = [["created_at", "user_id", "user", "platform", "type", "status", "title", "url", "error"]]
    for d in dls:
        dl_rows.append([
            to_local(d.created_at), d.user_id, names.get(d.user_id, ""), d.platform or "",
            d.content_type or "", d.status or "", titles.get(d.url, ""), d.url, (d.error or "")[:300],
        ])
    return {"users": user_rows, "downloads": dl_rows}


__all__ = [
    "TASHKENT", "to_local", "Activity", "activity", "top_users", "top_media",
    "Usage", "feature_usage", "find_users", "Profile", "user_profile", "export_rows",
]
