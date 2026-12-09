"""
scripts/test_db.py — connect to the configured DATABASE_URL and run a
round-trip against the `users` table.

Creates a dummy user, reads it back, deletes it, then prints PASS/FAIL.
Runs against SQLite (default) or Supabase/PostgreSQL depending on the
DATABASE_URL in `.env` (or the process environment).

    python scripts/test_db.py
"""

from __future__ import annotations

import asyncio
import os
import sys

# Allow `python scripts/test_db.py` from any working directory.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import delete, inspect, select

from config import settings
from database import AsyncSessionLocal, engine, init_db
from database.models import User

# A user id that can never collide with a real Telegram id.
TEST_USER_ID = 999_999_999


async def main() -> int:
    scheme = settings.database_url.split("://", 1)[0]
    print(f"driver:   {scheme}")

    try:
        await init_db()
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: init_db() raised {type(exc).__name__}: {exc}")
        return 1

    async with engine.connect() as conn:
        tables = await conn.run_sync(
            lambda c: sorted(inspect(c).get_table_names())
        )
    print(f"dialect:  {engine.dialect.name}")
    print(f"tables ({len(tables)}): {', '.join(tables)}")

    try:
        async with AsyncSessionLocal() as session:
            # Clean up after a previous interrupted run.
            await session.execute(
                delete(User).where(User.user_id == TEST_USER_ID)
            )
            await session.commit()

            session.add(
                User(user_id=TEST_USER_ID, username="dbtest", full_name="DB Test")
            )
            await session.commit()

            row = (
                await session.execute(
                    select(User).where(User.user_id == TEST_USER_ID)
                )
            ).scalar_one_or_none()
            if row is None:
                print("FAIL: inserted user not found on read-back")
                return 1
            if row.username != "dbtest":
                print(f"FAIL: unexpected username {row.username!r}")
                return 1

            await session.execute(
                delete(User).where(User.user_id == TEST_USER_ID)
            )
            await session.commit()

            gone = (
                await session.execute(
                    select(User).where(User.user_id == TEST_USER_ID)
                )
            ).scalar_one_or_none()
            if gone is not None:
                print("FAIL: cleanup delete did not remove the row")
                return 1

        print("PASS: connect -> create -> read -> delete")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
