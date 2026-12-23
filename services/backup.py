"""
services/backup.py — daily SQLite backup, sent to the admin on Telegram.

Every day at 04:00 Tashkent time (UTC+5) the database is snapshotted with
SQLite's online-backup API (consistent even while the bot is writing),
gzipped, kept on disk (the last KEEP_LOCAL copies in data/backups/) and sent
to ADMIN_ID as a document. Telegram is the off-server copy: if the VPS dies,
the newest backup is in the owner's chat.

The last backed-up day is stored in bot_state, so a restart never sends twice
and a bot that was offline at 04:00 catches up as soon as it starts.
The owner can also run /backup at any time.

Restore: stop the bot, `gunzip -c bot-YYYYMMDD-HHMM.db.gz > data/bot.db`,
start the bot.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from aiogram.types import FSInputFile

from config import settings
from database import AsyncSessionLocal, crud

logger = logging.getLogger(__name__)

TASHKENT = timezone(timedelta(hours=5))
BACKUP_HOUR = 4                      # 04:00 local: the quietest hour
KEEP_LOCAL = 7                       # on-disk copies to keep
TELEGRAM_LIMIT = 49 * 1024 * 1024    # Bot API upload limit (50 MB)
_STATE_KEY = "db_backup_last_day"
_PREFIX = "bot-"
_SUFFIX = ".db.gz"


@dataclass
class BackupResult:
    path: Path
    size: int          # gzipped bytes
    raw_size: int      # uncompressed bytes
    users: int
    integrity: str     # "ok" or SQLite's message


def sqlite_db_path() -> Optional[Path]:
    """Database file path for sqlite URLs; None for PostgreSQL / :memory:."""
    url = settings.database_url
    if not url.startswith("sqlite"):
        return None
    raw = url.split("///", 1)[-1].split("?", 1)[0]
    if not raw or raw.startswith(":memory:"):
        return None
    return Path(raw).resolve()


def backup_dir(db_path: Path) -> Path:
    return db_path.parent / "backups"


def _snapshot_sync(db_path: Path, dest_dir: Path, stamp: str) -> BackupResult:
    """Consistent snapshot -> integrity check -> gzip -> rotate (thread)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    raw = dest_dir / f".{_PREFIX}{stamp}.db.tmp"
    final = dest_dir / f"{_PREFIX}{stamp}{_SUFFIX}"
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
        try:
            dst = sqlite3.connect(raw)
            try:
                src.backup(dst)
                integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
                try:
                    users = int(dst.execute("SELECT COUNT(*) FROM users").fetchone()[0])
                except sqlite3.Error:
                    users = -1
            finally:
                dst.close()
        finally:
            src.close()

        raw_size = raw.stat().st_size
        tmp_gz = final.with_suffix(final.suffix + ".part")
        with raw.open("rb") as fin, gzip.open(tmp_gz, "wb", compresslevel=9) as fout:
            shutil.copyfileobj(fin, fout)
        tmp_gz.chmod(0o600)  # user data: readable by the bot user only
        tmp_gz.replace(final)
    finally:
        raw.unlink(missing_ok=True)

    # Rotation: newest KEEP_LOCAL survive.
    old = sorted(dest_dir.glob(f"{_PREFIX}*{_SUFFIX}"), reverse=True)[KEEP_LOCAL:]
    for path in old:
        path.unlink(missing_ok=True)

    return BackupResult(final, final.stat().st_size, raw_size, users, str(integrity))


async def make_backup() -> Optional[BackupResult]:
    """Create one backup file; None when the database is not a SQLite file."""
    db_path = sqlite_db_path()
    if db_path is None or not db_path.exists():
        logger.warning("Backup skipped: no SQLite database file (%s)", settings.database_url)
        return None
    stamp = datetime.now(TASHKENT).strftime("%Y%m%d-%H%M")
    return await asyncio.to_thread(_snapshot_sync, db_path, backup_dir(db_path), stamp)


def _caption(result: BackupResult) -> str:
    status = "✅ OK" if result.integrity == "ok" else f"⚠️ {result.integrity[:200]}"
    users = "?" if result.users < 0 else str(result.users)
    return (
        "🗄 <b>Database backup</b>\n"
        f"📅 {datetime.now(TASHKENT):%Y-%m-%d %H:%M} (Tashkent)\n"
        f"👥 Users: {users}\n"
        f"📦 {result.size / 1024:.1f} KB (raw {result.raw_size / 1024:.1f} KB)\n"
        f"🔎 Integrity: {status}\n"
        "♻️ Restore: <code>gunzip -c FILE &gt; data/bot.db</code>"
    )


async def send_backup(bot: Any, chat_id: Optional[int] = None) -> Optional[BackupResult]:
    """Make a backup and send it to chat_id (default: the admin)."""
    chat_id = chat_id or settings.admin_id
    result = await make_backup()
    if result is None:
        return None
    if result.size > TELEGRAM_LIMIT:
        await bot.send_message(
            chat_id,
            _caption(result) + f"\n\n⚠️ Too big for Telegram, kept on the server only:\n"
            f"<code>{result.path}</code>",
            parse_mode="HTML",
        )
    else:
        await bot.send_document(
            chat_id,
            FSInputFile(result.path, filename=result.path.name),
            caption=_caption(result),
            parse_mode="HTML",
            disable_notification=True,
        )
    logger.info("Backup %s (%d bytes, users=%d) sent to %s",
                result.path.name, result.size, result.users, chat_id)
    return result


def seconds_until_next_slot(now: datetime) -> float:
    slot = now.replace(hour=BACKUP_HOUR, minute=0, second=0, microsecond=0)
    if slot <= now:
        slot += timedelta(days=1)
    return max(60.0, (slot - now).total_seconds())


async def backup_worker(bot: Any) -> None:
    """Background loop: one backup per day, at/after 04:00 Tashkent."""
    if sqlite_db_path() is None:
        logger.info("Backup worker disabled (database is not a SQLite file)")
        return
    logger.info("Backup worker started (daily %02d:00 Tashkent -> admin)", BACKUP_HOUR)
    while True:
        try:
            now = datetime.now(TASHKENT)
            today = now.strftime("%Y-%m-%d")
            if now.hour >= BACKUP_HOUR:
                async with AsyncSessionLocal() as session:
                    last = await crud.get_state(session, _STATE_KEY)
                if last != today:
                    await send_backup(bot)
                    # Mark only after a successful send: a failed one is
                    # retried at the next check instead of being lost.
                    async with AsyncSessionLocal() as session:
                        await crud.set_state(session, _STATE_KEY, today)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never kill the worker
            logger.exception("Backup worker error; retrying in 1 hour")
            await asyncio.sleep(3600)
            continue
        await asyncio.sleep(seconds_until_next_slot(datetime.now(TASHKENT)))


__all__ = ["backup_worker", "send_backup", "make_backup", "sqlite_db_path"]
