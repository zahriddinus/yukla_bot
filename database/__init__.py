"""
database/__init__.py — engine, session factory and initialisation helpers.

Exposes `init_db()`, `close_db()` and the `AsyncSession` factory
so other modules can simply do:

    from database import AsyncSessionLocal, init_db

SQLite tuning:
  * WAL (Write-Ahead Logging) mode is enabled so readers don't block
    writers and vice versa. This removes most "database is locked" errors
    when many users hit the bot at the same time.
  * busy_timeout makes SQLite wait instead of failing instantly when a
    write lock is held.
  * synchronous=NORMAL is safe with WAL and much faster than FULL.
"""

from __future__ import annotations

import inspect
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from config import settings
from database.models import Base

logger = logging.getLogger(__name__)

def _normalize_db_url(url: str) -> str:
    """
    Make third-party PostgreSQL URLs work with the asyncpg async driver.

    * `postgres://` and `postgresql://` are rewritten to
      `postgresql+asyncpg://`. The bare schemes would otherwise load the
      *synchronous* psycopg2 driver, which create_async_engine() cannot use.
    * `sslmode=` is rewritten to `ssl=`. asyncpg rejects the libpq name
      ("connect() got an unexpected keyword argument 'sslmode'"), yet Neon
      and Supabase hand out `?sslmode=require`.
    """
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    return url.replace("?sslmode=", "?ssl=").replace("&sslmode=", "&ssl=")


_db_url = _normalize_db_url(settings.database_url)

# Parse the URL to make sure the parent folder exists for SQLite files
_db_path = _db_url.split("///")[-1]
_is_sqlite = _db_url.startswith("sqlite")
# PostgreSQL (Supabase, Neon, RDS, ...) — used by init_db() to pick the right DDL
_is_postgres = _db_url.startswith("postgres")

if _is_sqlite and _db_path and not _db_path.startswith(":memory:"):
    Path(_db_path).parent.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
# For SQLite we pass connect_args so that aiosqlite waits instead of raising
# "database is locked" the moment two coroutines try to write.
_connect_args: dict = {}
if _is_sqlite:
    _connect_args = {
        "timeout": 30,        # 30 s busy timeout at the DBAPI level
        "check_same_thread": False,
    }

engine: AsyncEngine = create_async_engine(
    _db_url,
    echo=False,
    future=True,
    # SQLite uses a single file; a small pool is enough and avoids
    # creating dozens of connections that fight over the write lock.
    pool_size=5,
    max_overflow=10,
    pool_pre_ping=True,
    pool_recycle=1800,
    connect_args=_connect_args,
)


# --------------------------------------------------------------------------- #
# SQLite PRAGMAs
# --------------------------------------------------------------------------- #
if _is_sqlite:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, connection_record):  # noqa: ANN001
        """
        Enable WAL mode and a generous busy timeout on every new connection.

        WAL allows concurrent readers with a single writer, which is exactly
        what a Telegram bot needs when many users send links at the same time.
        """
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")   # 30 s
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA temp_store=MEMORY")
        finally:
            cursor.close()


# Session factory — create one session per unit of work
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def init_db() -> None:
    """Create all tables if they do not exist yet (idempotent)."""
    logger.info("Database driver: %s", _db_url.split("://", 1)[0])
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Add is_active / is_blocked to the users table if it predates those
        # columns. The two dialects need different DDL:
        #   * SQLite has no ALTER ... ADD COLUMN IF NOT EXISTS, so we try each
        #     statement and swallow the "duplicate column" error.
        #   * PostgreSQL supports IF NOT EXISTS natively.
        # Models store these flags as BIGINT 1/0, so the fallback DDL matches
        # the column type create_all would have produced.
        if _is_sqlite:
            ddls = (
                "ALTER TABLE users ADD COLUMN is_active INTEGER DEFAULT 1",
                "ALTER TABLE users ADD COLUMN is_blocked INTEGER DEFAULT 0",
                "ALTER TABLE users ADD COLUMN is_bot BOOLEAN NOT NULL DEFAULT 0",
                "ALTER TABLE users ADD COLUMN last_seen TIMESTAMP",
            )
        elif _is_postgres:
            ddls = (
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BIGINT DEFAULT 1",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_blocked BIGINT DEFAULT 0",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_bot BOOLEAN NOT NULL DEFAULT FALSE",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen TIMESTAMP WITH TIME ZONE",
            )
        else:
            ddls = ()
        for ddl in ddls:
            try:
                await conn.execute(text(ddl))
            except Exception:
                pass  # column already exists
        await _run_migrations(conn)

    # One-time user cleanup: dedupe rows, drop bots, enforce UNIQUE(user_id).
    await _run_user_dedup_migration(engine)


# One-time data migrations, tracked in a tiny `migrations` table so each
# runs exactly once even across restarts (idempotent by construction).
_HASH_URL_MIGRATION = "purge_media_cache_hash_url_v2"


async def _run_migrations(conn) -> None:
    """
    Apply recorded one-time migrations.

    BUG A1: hash_url used to strip the query string, so old media_cache rows
    were keyed by a truncated hash that no longer matches anything. They are
    now unreachable and would sit in the DB forever — purge them once.
    """
    await conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS migrations ("
            "name TEXT PRIMARY KEY, "
            # TIMESTAMP (not DATETIME): DATETIME is not a valid type name in
            # PostgreSQL, while SQLite accepts TIMESTAMP fine.
            "applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
    )
    applied = await conn.execute(
        text("SELECT 1 FROM migrations WHERE name = :name"),
        {"name": _HASH_URL_MIGRATION},
    )
    if applied.first() is not None:
        return

    result = await conn.execute(text("DELETE FROM media_cache"))
    purged = result.rowcount or 0
    await conn.execute(
        text("INSERT INTO migrations (name) VALUES (:name)"),
        {"name": _HASH_URL_MIGRATION},
    )
    logger.info(
        "Purged %d stale media_cache rows (hash_url migration)", purged
    )


# --------------------------------------------------------------------------- #
# One-time user dedup + UNIQUE(user_id) migration (BUG 1, 2, 5, 6)
# --------------------------------------------------------------------------- #
_USER_DEDUP_MIGRATION = "dedup_users_unique_user_id_v1"
_user_dedup_done = False


def _sqlite_db_file() -> Optional[Path]:
    """Return the on-disk SQLite file path, or None for in-memory DBs."""
    if not _is_sqlite or not _db_path or _db_path.startswith(":memory:"):
        return None
    return Path(_db_path)


def _backup_sqlite_db() -> bool:
    """
    Copy the SQLite database to ``<db>.bak.YYYYmmdd_HHMMSS``.

    Returns False when the backup cannot be written; the caller must then
    abort the destructive part of the migration.
    """
    db_file = _sqlite_db_file()
    if db_file is None or not db_file.exists():
        return True  # in-memory DB / first run: nothing to protect
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup = db_file.with_name(f"{db_file.name}.bak.{stamp}")
    try:
        shutil.copy2(db_file, backup)
        logger.info("SQLite backup written to %s", backup)
        return True
    except Exception:
        logger.critical(
            "FATAL: cannot back up %s to %s — aborting user dedup migration",
            db_file,
            backup,
            exc_info=True,
        )
        return False


async def _ensure_migrations_table(conn: AsyncConnection) -> None:
    """Create the tiny ``migrations`` bookkeeping table if needed."""
    await conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS migrations ("
            "name TEXT PRIMARY KEY, "
            "applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
    )


async def _migration_applied(conn: AsyncConnection, name: str) -> bool:
    """True when the named one-time migration was already applied."""
    result = await conn.execute(
        text("SELECT 1 FROM migrations WHERE name = :name"), {"name": name}
    )
    return result.first() is not None


async def _mark_migration_applied(conn: AsyncConnection, name: str) -> None:
    """Record a one-time migration so it never runs again."""
    await conn.execute(
        text("INSERT INTO migrations (name) VALUES (:name)"), {"name": name}
    )


async def _user_columns(
    conn: AsyncConnection, dialect: str
) -> dict[str, dict[str, Any]]:
    """Return ``{column_name: metadata}`` for the ``users`` table."""
    if dialect == "sqlite":
        rows = (await conn.execute(text("PRAGMA table_info('users')"))).all()
        return {
            str(row[1]): {
                "name": str(row[1]),
                "type": row[2] or "TEXT",
                "notnull": bool(row[3]),
                "dflt_value": row[4],
                "pk": bool(row[5]),
            }
            for row in rows
        }
    rows = (
        await conn.execute(
            text(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_name = 'users'"
            )
        )
    ).all()
    return {
        str(row[0]): {
            "name": str(row[0]),
            "type": row[1] or "TEXT",
            "notnull": row[2] == "NO",
            "dflt_value": row[3],
            "pk": False,
        }
        for row in rows
    }


async def _dedupe_users(
    conn: AsyncConnection, dialect: str, columns: dict[str, dict[str, Any]]
) -> None:
    """
    Delete duplicate ``users`` rows, keeping the oldest row per user_id.

    BUG 1/2: the bare-INSERT registration path produced duplicate rows when
    ``users.user_id`` had no UNIQUE constraint. Keep the row with the smallest
    surrogate id (or rowid) so download/history foreign keys stay valid.
    """
    groups = (
        await conn.execute(
            text(
                "SELECT COUNT(*) FROM ("
                "SELECT user_id FROM users GROUP BY user_id HAVING COUNT(*) > 1"
                ") AS duplicate_groups"
            )
        )
    ).scalar_one()
    if not int(groups or 0):
        return

    if "id" in columns:
        stmt = text(
            "DELETE FROM users WHERE id NOT IN "
            "(SELECT MIN(id) FROM users GROUP BY user_id)"
        )
    elif dialect == "sqlite":
        stmt = text(
            "DELETE FROM users WHERE rowid NOT IN "
            "(SELECT MIN(rowid) FROM users GROUP BY user_id)"
        )
    else:
        logger.warning(
            "Duplicate user_id rows exist but no surrogate id column is "
            "available; skipping dedup on dialect %s",
            dialect,
        )
        return

    result = await conn.execute(stmt)
    logger.info("Deduped users: removed %s duplicate row(s)", result.rowcount)


async def _delete_bot_users(
    conn: AsyncConnection, dialect: str, columns: dict[str, dict[str, Any]]
) -> None:
    """Delete rows that belong to Telegram bot accounts (BUG 5)."""
    if "is_bot" not in columns:
        return
    if dialect == "sqlite":
        # SQLite stores booleans as 0/1 and accepts the literal 1 everywhere.
        stmt = text("DELETE FROM users WHERE is_bot = 1")
    else:
        stmt = text("DELETE FROM users WHERE is_bot IS TRUE")
    result = await conn.execute(stmt)
    logger.info("Removed %s bot row(s) from users", result.rowcount)


async def _sqlite_user_id_is_unique(
    conn: AsyncConnection, columns: dict[str, dict[str, Any]]
) -> bool:
    """True when ``users.user_id`` is already PK or covered by a UNIQUE index."""
    meta = columns.get("user_id")
    if meta and meta.get("pk"):
        return True
    indexes = (await conn.execute(text("PRAGMA index_list('users')"))).all()
    for row in indexes:
        # row = (seq, name, unique, origin, partial)
        if not row[2]:
            continue
        index_name = str(row[1])
        info = (
            await conn.execute(text(f"PRAGMA index_info('{index_name}')"))
        ).all()
        if len(info) == 1 and str(info[0][2]) == "user_id":
            return True
    return False


async def _sqlite_recreate_users(
    conn: AsyncConnection, columns: dict[str, dict[str, Any]]
) -> None:
    """
    Rebuild the users table with ``UNIQUE(user_id)``.

    SQLite cannot add a UNIQUE constraint to an existing column with ALTER
    TABLE, so the table is recreated, copied, dropped and renamed. Foreign
    key enforcement is disabled for the duration to avoid cascading deletes.
    """
    await conn.execute(text("PRAGMA foreign_keys=OFF"))
    try:
        col_defs: list[str] = []
        col_names: list[str] = []
        for name, meta in columns.items():
            parts = [f'"{name}"', str(meta.get("type") or "TEXT")]
            if meta.get("pk"):
                parts.append("PRIMARY KEY")
            if meta.get("notnull"):
                parts.append("NOT NULL")
            if meta.get("dflt_value") is not None:
                parts.append(f"DEFAULT {meta['dflt_value']}")
            if name == "user_id" and not meta.get("pk"):
                parts.append("UNIQUE")
            col_defs.append(" ".join(parts))
            col_names.append(f'"{name}"')

        column_list = ", ".join(col_names)
        await conn.execute(text("DROP TABLE IF EXISTS users_new"))
        await conn.execute(
            text(f"CREATE TABLE users_new ({', '.join(col_defs)})")
        )
        await conn.execute(
            text(
                f"INSERT INTO users_new ({column_list}) "
                f"SELECT {column_list} FROM users"
            )
        )
        await conn.execute(text("DROP TABLE users"))
        await conn.execute(text("ALTER TABLE users_new RENAME TO users"))
        logger.info("Rebuilt users table with UNIQUE(user_id) (SQLite)")
    finally:
        await conn.execute(text("PRAGMA foreign_keys=ON"))


async def _ensure_unique_user_id_postgres(conn: AsyncConnection) -> None:
    """Add ``UNIQUE(user_id)`` on PostgreSQL when it is missing."""
    exists = await conn.execute(
        text(
            "SELECT 1 "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name "
            " AND tc.table_schema = kcu.table_schema "
            "WHERE tc.table_name = 'users' "
            "  AND tc.constraint_type IN ('UNIQUE', 'PRIMARY KEY') "
            "  AND kcu.column_name = 'user_id' "
            "LIMIT 1"
        )
    )
    if exists.first() is not None:
        return
    await conn.execute(
        text(
            "ALTER TABLE users "
            "ADD CONSTRAINT uq_users_user_id UNIQUE (user_id)"
        )
    )
    logger.info("Added UNIQUE constraint uq_users_user_id (PostgreSQL)")


async def _convert_timestamps_to_utc(
    conn: AsyncConnection, dialect: str, columns: dict[str, dict[str, Any]]
) -> None:
    """Best-effort conversion of naive timestamps to UTC-aware values."""
    if dialect == "sqlite":
        # SQLite stores datetimes as text and SQLAlchemy already binds aware
        # UTC values as UTC wall-clock strings; nothing to rewrite.
        logger.info(
            "SQLite timestamps are stored as UTC wall-clock text; "
            "no conversion needed"
        )
        return
    if dialect != "postgresql":
        return
    for column in ("created_at", "updated_at", "last_seen"):
        if column not in columns:
            continue
        col_type = str(columns[column].get("type") or "").lower()
        # Only rewrite NAIVE timestamps. Rewriting an already tz-aware column
        # with "AT TIME ZONE 'UTC'" would shift the values a second time.
        if "timestamp" not in col_type or "without time zone" not in col_type:
            continue
        try:
            await conn.execute(
                text(
                    f'ALTER TABLE users ALTER COLUMN "{column}" '
                    f"TYPE TIMESTAMP WITH TIME ZONE "
                    f'USING "{column}" AT TIME ZONE \'UTC\''
                )
            )
        except Exception:
            logger.warning(
                "Could not convert users.%s to timestamptz",
                column,
                exc_info=True,
            )


async def _run_user_dedup_migration(engine: AsyncEngine) -> None:
    """
    One-time, idempotent cleanup of the users table (BUG 1, 2, 5, 6).

    Steps:
      1. Back up the SQLite file (abort on failure).
      2. Deduplicate rows, keeping the oldest row per ``user_id``.
      3. Delete bot accounts (``is_bot = true``).
      4. Enforce ``UNIQUE(user_id)`` (dialect-aware).
      5. Best-effort timestamp normalisation to UTC.
    """
    global _user_dedup_done
    if _user_dedup_done:
        return

    dialect = engine.dialect.name
    if dialect == "sqlite":
        # Check BEFORE backing up: the backup used to be written on every
        # start (one new data/*.bak.* file per restart) even though the
        # migration had long been applied.
        async with engine.connect() as check:
            await _ensure_migrations_table(check)
            applied = await _migration_applied(check, _USER_DEDUP_MIGRATION)
            await check.commit()
        if applied:
            _user_dedup_done = True
            return
        if not _backup_sqlite_db():
            return

    if dialect == "sqlite":
        # PRAGMA foreign_keys cannot change inside a transaction, so the
        # SQLite path uses an AUTOCOMMIT connection.
        async with engine.connect() as raw:
            # SQLAlchemy 2.1 made AsyncConnection.execution_options() async;
            # 2.0.x returns the connection synchronously. Support both.
            configured = raw.execution_options(isolation_level="AUTOCOMMIT")
            if inspect.isawaitable(configured):
                conn = await configured
            else:
                conn = configured
            await _ensure_migrations_table(conn)
            if await _migration_applied(conn, _USER_DEDUP_MIGRATION):
                _user_dedup_done = True
                return
            columns = await _user_columns(conn, dialect)
            await _dedupe_users(conn, dialect, columns)
            await _delete_bot_users(conn, dialect, columns)
            if not await _sqlite_user_id_is_unique(conn, columns):
                await _sqlite_recreate_users(conn, columns)
            await _convert_timestamps_to_utc(conn, dialect, columns)
            await _mark_migration_applied(conn, _USER_DEDUP_MIGRATION)
    else:
        async with engine.begin() as conn:
            await _ensure_migrations_table(conn)
            if await _migration_applied(conn, _USER_DEDUP_MIGRATION):
                _user_dedup_done = True
                return
            columns = await _user_columns(conn, dialect)
            await _dedupe_users(conn, dialect, columns)
            await _delete_bot_users(conn, dialect, columns)
            if dialect == "postgresql":
                await _ensure_unique_user_id_postgres(conn)
            await _convert_timestamps_to_utc(conn, dialect, columns)
            await _mark_migration_applied(conn, _USER_DEDUP_MIGRATION)

    _user_dedup_done = True
    logger.info("User dedup migration finished (dialect=%s)", dialect)


async def close_db() -> None:
    """Dispose the async engine and close all pooled connections."""
    await engine.dispose()


__all__ = ["AsyncSessionLocal", "engine", "init_db", "close_db", "Base"]