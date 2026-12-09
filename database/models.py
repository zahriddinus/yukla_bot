"""
database/models.py — SQLAlchemy ORM models.

Tables:
    users      — every user (or group member) known to the bot
    downloads  — one row per media download request
    history    — Shazam / recognition history entries
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    """Timezone-aware UTC timestamp (single source of truth for all writes)."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Declarative base class for all ORM models."""


class User(Base):
    """Registered bot user (also used for group members)."""

    __tablename__ = "users"

    # Telegram user id (64-bit). Primary key AND explicitly unique so the
    # database also enforces one row per Telegram account (dedup migration).
    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, unique=True, index=True, nullable=False
    )
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # ISO language code: uz / ru / en. Default is uz
    language: Mapped[str] = mapped_column(String(2), default="uz", server_default="uz")
    # "user" or "admin"
    role: Mapped[str] = mapped_column(String(16), default="user", server_default="user")
    is_banned: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    # 0 if user blocked the bot or account deleted, 1 if active
    is_active: Mapped[int] = mapped_column(BigInteger, default=1, server_default="1")
    # 1 once Telegram told us this user blocked the bot (TelegramForbiddenError)
    is_blocked: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    # 1 after the user has picked a language (so /start can re-show the menu)
    onboarded: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    # Telegram bots must never be counted as real users.
    is_bot: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow
    )
    # Updated on every visit; the closest equivalent of "last seen".
    last_seen: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow,
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=_utcnow,
        default=_utcnow,
    )

    # Relationships
    downloads: Mapped[list["Download"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    history: Mapped[list["History"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    saved_songs: Mapped[list["SavedSong"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )

    @property
    def is_admin(self) -> bool:
        """True when the user is the bot owner/admin."""
        return self.role == "admin"

    def __repr__(self) -> str:
        """Readable representation for logs."""
        return f"<User {self.user_id} lang={self.language} role={self.role}>"


class Download(Base):
    """A single media download request."""

    __tablename__ = "downloads"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.user_id", ondelete="CASCADE")
    )
    url: Mapped[str] = mapped_column(Text)
    # instagram / tiktok / youtube / snapchat / likee / pinterest / other
    platform: Mapped[str] = mapped_column(String(32), default="other", server_default="other")
    # video / audio / image / photo
    content_type: Mapped[str] = mapped_column(String(16), default="video", server_default="video")
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    file_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    file_size: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow
    )

    user: Mapped["User"] = relationship(back_populates="downloads")

    def __repr__(self) -> str:
        """Readable representation for logs."""
        return f"<Download {self.id} {self.platform} {self.status}>"


class History(Base):
    """Music recognition (Shazam) history entry."""

    __tablename__ = "history"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.user_id", ondelete="CASCADE")
    )
    title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    artist: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # where the recognition came from: voice / audio / video / video_note / text / lyrics
    source: Mapped[str] = mapped_column(String(16), default="voice", server_default="voice")
    # external links (JSON string) — Spotify / YouTube
    links: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow
    )

    user: Mapped["User"] = relationship(back_populates="history")

    def __repr__(self) -> str:
        """Readable representation for logs."""
        return f"<History {self.id} {self.artist} - {self.title}>"


class SavedSong(Base):
    """A song saved by the user to their personal playlist."""

    __tablename__ = "saved_songs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.user_id", ondelete="CASCADE")
    )
    title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    artist: Mapped[str] = mapped_column(String(255), default="", server_default="")
    spotify_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    youtube_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    image_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    saved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow
    )

    user: Mapped["User"] = relationship(back_populates="saved_songs")

    def __repr__(self) -> str:
        return f"<SavedSong {self.user_id} {self.artist} - {self.title}>"


class MediaCache(Base):
    """Cached Telegram file_id by media URL to avoid re-downloading."""

    __tablename__ = "media_cache"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # SHA-256 hash of normalized URL for fast lookups
    url_hash: Mapped[str] = mapped_column(String(64), index=True)
    url: Mapped[str] = mapped_column(Text)
    platform: Mapped[str] = mapped_column(String(32), default="other", server_default="other")
    # video / audio / photo
    media_type: Mapped[str] = mapped_column(String(16), default="video", server_default="video")
    # Telegram file_id
    file_id: Mapped[str] = mapped_column(Text)
    file_size: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    caption: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow
    )

    def __repr__(self) -> str:
        return f"<MediaCache {self.platform}:{self.media_type} hash={self.url_hash[:8]}>"



class PlaylistShare(Base):
    """A public share code for a user's playlist (t.me/<bot>?start=pl_<code>)."""

    __tablename__ = "playlist_shares"

    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.user_id", ondelete="CASCADE"), unique=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow
    )


class ChartSubscriber(Base):
    """User who receives the weekly top chart every Monday."""

    __tablename__ = "chart_subscribers"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow
    )


class BotState(Base):
    """Tiny key/value store for bot-wide state (e.g. last weekly broadcast)."""

    __tablename__ = "bot_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="", server_default="")


class QuizScore(Base):
    """Points of one user in one chat for the "guess the song" game."""

    __tablename__ = "quiz_scores"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), default="", server_default="")
    points: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")


class LinkRef(Base):
    """
    Short numeric id for a media URL, used in "🎧 Audio / 🎬 Video" switch
    buttons (Telegram callback_data is limited to 64 bytes).
    """

    __tablename__ = "link_refs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    url_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    url: Mapped[str] = mapped_column(Text)
    platform: Mapped[str] = mapped_column(String(32), default="other", server_default="other")
    title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_utcnow
    )
