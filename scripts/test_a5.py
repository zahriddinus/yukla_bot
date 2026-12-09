"""
scripts/test_a5.py — standalone verification for BUG A5.

Checks that admin command handlers survive channel posts (from_user=None)
without raising and without attempting to send anything, while preserving
the existing behaviour for real admin / non-admin users.

Run:  .venv\\Scripts\\python.exe scripts\\test_a5.py
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings
from handlers import admin

ADMIN_ID = 424242
settings.admin_id = ADMIN_ID


def _(key, **kwargs):
    """Minimal fake translator: return the key unchanged."""
    return key


class FakeUser:
    def __init__(self, uid: int) -> None:
        self.id = uid


class FakeMessage:
    def __init__(self, from_user) -> None:
        self.from_user = from_user
        self.sent: list[str] = []

    async def answer(self, text, **kwargs):
        self.sent.append(text)
        return self


async def _stats_text_stub(_):
    return "STATS"


_results: list[tuple[str, bool]] = []


def check(name: str, cond: bool) -> None:
    _results.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL") + f"  {name}")


async def _run(handler, from_user):
    msg = FakeMessage(from_user)
    try:
        await handler(msg, _)
        return msg, None
    except Exception as exc:  # noqa: BLE001
        return msg, exc


async def main() -> int:
    admin._stats_text = _stats_text_stub

    # 1. Channel post (from_user=None) -> /admin: silent, no crash, no send.
    msg, exc = await _run(admin.cmd_admin, None)
    check("cmd_admin channel: no exception", exc is None)
    check("cmd_admin channel: no send", msg.sent == [])

    # 2. Channel post -> /stats: silent, no crash, no send.
    msg, exc = await _run(admin.cmd_stats, None)
    check("cmd_stats channel: no exception", exc is None)
    check("cmd_stats channel: no send", msg.sent == [])

    # 3. Real admin -> /admin proceeds normally.
    msg, exc = await _run(admin.cmd_admin, FakeUser(ADMIN_ID))
    check("cmd_admin admin: no exception", exc is None)
    check("cmd_admin admin: sent admin_panel", msg.sent == ["admin_panel"])

    # 4. Real admin -> /stats proceeds normally.
    msg, exc = await _run(admin.cmd_stats, FakeUser(ADMIN_ID))
    check("cmd_stats admin: no exception", exc is None)
    check("cmd_stats admin: sent stats", msg.sent == ["STATS"])

    # 5. Real non-admin user -> /admin: still gets admin_only.
    msg, exc = await _run(admin.cmd_admin, FakeUser(999))
    check("cmd_admin non-admin: no exception", exc is None)
    check("cmd_admin non-admin: sent admin_only", msg.sent == ["admin_only"])

    failed = [name for name, ok in _results if not ok]
    print()
    print(f"TOTAL: {len(_results) - len(failed)}/{len(_results)} passed")
    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
