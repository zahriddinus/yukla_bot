"""
scripts/verify_latency.py — end-to-end latency verification (FIX 2).

This script proves that the download pipeline no longer blocks the update
handler. It builds a synthetic aiogram ``Update`` carrying an Instagram URL,
pushes it through the REAL dispatcher middleware chain
(throttling -> user_check -> i18n -> handler) and measures:

  1. update ingest  -> handler entry       (must be  < 50 ms)
  2. handler entry  -> "Processing" reply  (must be < 100 ms)
  3. the heavy download is spawned as a background task: ``feed_update``
     returns while the download is still running.

No real Telegram API call is made (``StubSession``) and no real download
happens (``downloader.download`` is replaced with a long-running stub). The
database is redirected to a throw-away SQLite file so the live ``data/bot.db``
is never touched.

Run it directly::

    .\\venv\\Scripts\\python.exe scripts\\verify_latency.py

It is also written in pytest style (``test_*`` functions) so it can be
collected by pytest / CI later.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# --------------------------------------------------------------------------- #
# Isolate the process BEFORE importing the project:
#   * throw-away database in the OS temp dir (never touch data/bot.db),
#   * quiet logs.
# --------------------------------------------------------------------------- #
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_DB_PATH = Path(tempfile.gettempdir()) / "yukla_verify_latency.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_PATH.as_posix()}"
os.environ.setdefault("LOG_LEVEL", "WARNING")

import asyncio  # noqa: E402
import time  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from typing import Any, Awaitable, Callable  # noqa: E402

from aiogram import BaseMiddleware, Bot, Dispatcher  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import Chat, Message, TelegramObject, Update, User  # noqa: E402

import handlers.download as download_module  # noqa: E402
from database import init_db  # noqa: E402
from handlers import register_handlers, register_middlewares  # noqa: E402
from services import task_manager  # noqa: E402

TEST_URL = "https://www.instagram.com/p/Cx1y2z3AbCd/"
TEST_USER_ID = 999_000_111

# Timestamps recorded while the synthetic update travels the pipeline.
PROBE: dict[str, Any] = {}

# Methods that answer with a Message object (everything else answers True).
_MESSAGE_RETURNING = {
    "SendMessage",
    "SendPhoto",
    "SendVideo",
    "SendAudio",
    "SendDocument",
    "SendAnimation",
    "SendVoice",
    "SendSticker",
    "EditMessageText",
    "EditMessageCaption",
    "EditMessageReplyMarkup",
    "EditMessageMedia",
}


class StubSession(BaseSession):
    """A Bot session that answers every Telegram API call locally (no network)."""

    async def make_request(
        self,
        bot: Bot,
        method: Any,
        timeout: int | None = None,
    ) -> Any:
        name = type(method).__name__
        # The first message send is the "⏳ Processing..." status reply
        # (now a sticker — SendSticker — but still the first message).
        if name in {"SendMessage", "SendSticker"} and "status_at" not in PROBE:
            PROBE["status_at"] = time.perf_counter()
        return self._result(name, bot)

    def _result(self, name: str, bot: Bot) -> Any:
        if name == "GetMe":
            return User(id=bot.id, is_bot=True, first_name="TestBot", username="test_bot")
        if name in _MESSAGE_RETURNING:
            return Message(
                message_id=1,
                date=datetime.now(timezone.utc),
                chat=Chat(id=TEST_USER_ID, type="private"),
            )
        if name == "SendMediaGroup":
            return [self._result("SendMessage", bot)]
        # deleteMessage / answerCallbackQuery / setMyCommands ...
        return True

    async def close(self) -> None:
        """Nothing to close — this session never opens a connection."""

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ):
        """Never used in this test; kept to satisfy the abstract interface."""
        if False:  # pragma: no cover - makes this an async generator
            yield b""


class EntryProbe(BaseMiddleware):
    """Inner middleware that records the exact moment a handler is entered."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if (
            isinstance(event, Message)
            and event.text
            and TEST_URL in event.text
            and "entry_at" not in PROBE
        ):
            PROBE["entry_at"] = time.perf_counter()
        return await handler(event, data)


def _make_update(user_id: int, update_id: int) -> Update:
    """Build a synthetic Update with a private-chat message containing a URL."""
    return Update(
        update_id=update_id,
        message=Message(
            message_id=update_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Latency Tester"),
            text=TEST_URL,
        ),
    )


async def _cancel_background() -> None:
    """Cancel every tracked background task and let the loop settle."""
    for task in list(task_manager._background_tasks):  # noqa: SLF001
        task.cancel()
    await asyncio.sleep(0)


async def _cleanup_db() -> None:
    """Dispose the throw-away database engine and remove its files."""
    from database import close_db

    await close_db()
    for suffix in ("", "-wal", "-shm"):
        leftover = Path(str(_DB_PATH) + suffix)
        try:
            leftover.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - best effort on Windows
            pass


async def _scenario() -> dict[str, Any]:
    """Run the synthetic update once and return the measured metrics."""
    PROBE.clear()
    task_manager._background_tasks.clear()  # noqa: SLF001 - test-only cleanup

    for suffix in ("", "-wal", "-shm"):
        leftover = Path(str(_DB_PATH) + suffix)
        if leftover.exists():
            leftover.unlink()

    await init_db()

    bot = Bot(token="123456:TEST_TOKEN_FOR_LATENCY_CHECK", session=StubSession())
    dp = Dispatcher()
    register_middlewares(dp)
    register_handlers(dp)
    # Exact handler-entry probe (runs after throttling -> user_check -> i18n).
    download_module.router.message.middleware(EntryProbe())

    # Replace the real downloader with a stub that starts and then blocks
    # forever, proving the handler did NOT await the heavy work.
    started = asyncio.Event()
    finished = asyncio.Event()

    async def fake_download(url: str, **kwargs: Any) -> Any:
        started.set()
        await asyncio.Event().wait()  # never released
        finished.set()  # pragma: no cover - unreachable

    download_module.downloader.download = fake_download  # type: ignore[assignment]

    # Warm-up pass (NOT measured): pays the one-time costs (lazy imports,
    # SQLAlchemy/sqlite connection, WAL setup) that a long-running bot has
    # already absorbed. A different user id avoids the anti-spam throttle.
    PROBE.clear()
    await dp.feed_update(bot, _make_update(TEST_USER_ID + 1, 1))
    await _cancel_background()
    started.clear()

    # Measured pass.
    PROBE.clear()
    update = _make_update(TEST_USER_ID, 2)
    ingest_at = time.perf_counter()
    await dp.feed_update(bot, update)
    returned_at = time.perf_counter()

    # Give the spawned background task a moment to start (but not to finish).
    for _ in range(50):
        if started.is_set():
            break
        await asyncio.sleep(0.01)

    metrics = {
        "ingest_to_entry_ms": (PROBE["entry_at"] - ingest_at) * 1000,
        "entry_to_status_ms": (PROBE["status_at"] - PROBE["entry_at"]) * 1000,
        "feed_update_returned_ms": (returned_at - ingest_at) * 1000,
        "background_started": started.is_set(),
        "background_finished": finished.is_set(),
        "active_tasks_after_return": task_manager.active_task_count(),
    }

    # Clean up the never-ending background task and the throw-away database.
    await _cancel_background()
    await _cleanup_db()

    return metrics


_CACHE: dict[str, Any] | None = None


def _metrics() -> dict[str, Any]:
    """Run the scenario once (cached) and return the metrics."""
    global _CACHE
    if _CACHE is None:
        _CACHE = asyncio.run(_scenario())
    return _CACHE


# --------------------------------------------------------------------------- #
# pytest-style assertions (CI-ready)
# --------------------------------------------------------------------------- #
def test_ingest_to_handler_entry_is_fast() -> None:
    m = _metrics()
    assert m["ingest_to_entry_ms"] < 50, (
        f"update ingest -> handler entry took {m['ingest_to_entry_ms']:.2f} ms "
        "(limit 50 ms)"
    )


def test_handler_to_status_reply_is_fast() -> None:
    m = _metrics()
    assert m["entry_to_status_ms"] < 100, (
        f"handler -> 'Processing' reply took {m['entry_to_status_ms']:.2f} ms "
        "(limit 100 ms)"
    )


def test_heavy_work_is_spawned_in_background() -> None:
    m = _metrics()
    assert m["background_started"] is True, "the heavy download never started"
    assert m["background_finished"] is False, (
        "the heavy download finished before the handler returned — it was awaited"
    )
    assert m["active_tasks_after_return"] >= 1, (
        "no background task is tracked after the handler returned"
    )


def _main() -> int:
    m = _metrics()
    print("Latency verification (synthetic Update, no real Telegram API calls)")
    print(f"  ingest  -> handler entry : {m['ingest_to_entry_ms']:8.2f} ms  (limit 50)")
    print(f"  handler -> status reply  : {m['entry_to_status_ms']:8.2f} ms  (limit 100)")
    print(f"  feed_update returned in  : {m['feed_update_returned_ms']:8.2f} ms")
    print(f"  heavy download started   : {m['background_started']}")
    print(f"  heavy download finished  : {m['background_finished']}")
    print(f"  background tasks pending : {m['active_tasks_after_return']}")

    test_ingest_to_handler_entry_is_fast()
    test_handler_to_status_reply_is_fast()
    test_heavy_work_is_spawned_in_background()

    print("\nALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
