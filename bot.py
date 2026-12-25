"""
bot.py — main entry point of the Telegram bot.

Run it with:      python bot.py

Responsibilities:
  * load configuration and locale files
  * create the database tables
  * attach middlewares and handlers
  * start the background cleanup worker
  * start long-polling (standard Telegram Bot API, 50 MB limit)
"""

from __future__ import annotations
import asyncio
import sys
import logging
from typing import Optional

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramForbiddenError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat, ErrorEvent

from config import settings
from database import AsyncSessionLocal, close_db, init_db
from database import crud
from handlers import register_handlers, register_middlewares
from middlewares.i18n import translator
from services.cleanup import cleanup_worker
from services.weekly import weekly_chart_worker
from services.backup import backup_worker
from services.health import health_worker
from services.daily_report import report_worker
from services.warmup import warmup
from utils.logger import setup_logging
from utils.telegram import IgnoreStaleCallbackAnswer

logger = logging.getLogger(__name__)


def _command_description(language: str, key: str) -> str:
    """Return a safe BotCommand description (never None, max 64 chars)."""
    text = translator.t(language, key)
    if not text:
        text = key  # fallback: show the key itself
    return text[:64]


async def _set_commands(bot: Bot) -> None:
    """
    Register the bot menu commands (shown in the chat input field).

    Descriptions come from the locale files (default language),
    because the Telegram Bot API only supports one global command list.
    """
    code = settings.default_language
    commands = [
        BotCommand(command="start", description=_command_description(code, "cmd_start")),
        BotCommand(command="my", description=_command_description(code, "cmd_my")),
        BotCommand(command="playlist", description=_command_description(code, "cmd_playlist")),
        BotCommand(command="round", description=_command_description(code, "cmd_round")),
        BotCommand(command="mood", description=_command_description(code, "cmd_mood")),
        BotCommand(command="foryou", description=_command_description(code, "cmd_foryou")),
        BotCommand(command="top", description=_command_description(code, "cmd_top")),
        BotCommand(command="new", description=_command_description(code, "cmd_new")),
        BotCommand(command="quiz", description=_command_description(code, "cmd_quiz")),
        BotCommand(command="settings", description=_command_description(code, "cmd_settings")),
        BotCommand(command="help", description=_command_description(code, "cmd_help")),
    ]
    await bot.set_my_commands(commands)

    # The owner's private chat gets its own list: everything above plus the
    # admin commands. Nobody else sees /admin or /user in their menu (and the
    # handlers refuse non-admins anyway). A chat-scoped list REPLACES the
    # default one in that chat, so it must repeat the public commands.
    if settings.admin_id:
        admin_commands = commands + [
            BotCommand(command="admin", description=_command_description(code, "cmd_admin")),
            BotCommand(command="user", description=_command_description(code, "cmd_user")),
            BotCommand(command="backup", description=_command_description(code, "cmd_backup")),
            BotCommand(command="report", description=_command_description(code, "cmd_report")),
        ]
        try:
            await bot.set_my_commands(
                admin_commands, scope=BotCommandScopeChat(chat_id=settings.admin_id)
            )
        except Exception:  # noqa: BLE001 - admin has not /start-ed the bot yet
            logger.warning(
                "Could not set the admin command menu (admin must /start the bot first)"
            )


def _extract_user_id(update: object) -> Optional[int]:
    """
    Best-effort user id from an aiogram Update (FIX 4).

    The global error handler needs to know who triggered the update so it can
    mark them blocked on TelegramForbiddenError. Returns None for updates
    without a user (channel posts, inline results, etc.).
    """
    if update is None:
        return None
    for attr in (
        "message",
        "edited_message",
        "channel_post",
        "callback_query",
        "inline_query",
        "chosen_inline_result",
        "shipping_query",
        "pre_checkout_query",
        "my_chat_member",
        "chat_member",
        "chat_join_request",
    ):
        obj = getattr(update, attr, None)
        user = getattr(obj, "from_user", None) if obj is not None else None
        if user is not None:
            return user.id
    return None


async def on_error(event: ErrorEvent) -> bool:
    """
    Global error handler (FIX 4).

    * `TelegramForbiddenError` means the user blocked the bot (or deleted
      their account). We record that in the database so the middleware skips
      their future updates, and we never try to reply (we cannot).
    * Everything else is logged; we still return True so one failing update
      cannot flood the log with polling retries.
    """
    exc = event.exception

    if isinstance(exc, TelegramForbiddenError):
        user_id = _extract_user_id(event.update)
        if user_id and user_id != settings.admin_id:
            try:
                async with AsyncSessionLocal() as session:
                    await crud.set_user_blocked(session, user_id, True)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to mark user %s as blocked", user_id)
        logger.info("Bot blocked by user %s: %s", user_id, exc)
        return True

    logger.error(
        "Unhandled exception while processing update: %r", exc, exc_info=exc
    )
    return True


async def on_startup(bot: Bot) -> None:
    """Called once before polling starts."""
    me = await bot.get_me()
    # Resolve the bot username for deep links (t.me/<username>?startgroup=true).
    # Prefer the value from the environment; otherwise use the API result.
    if not settings.bot_username and me.username:
        settings.bot_username = me.username
    logger.info("Bot started as @%s (id=%s)", me.username, me.id)
    logger.info("Bot username: %s", settings.bot_username)
    if not getattr(me, "supports_inline_queries", False):
        logger.warning(
            "Inline mode is OFF — enable it in @BotFather: /setinline -> @%s",
            me.username,
        )
    try:
        await _set_commands(bot)
    except Exception:  # noqa: BLE001 - commands are not critical
        logger.exception("Failed to set bot commands")

    # FIX 8: warm up yt-dlp / shazamio / pydub / ffmpeg so the first request
    # is not slowed down by one-off imports.
    await warmup()

    # TikTok is blocked on some networks: detect it now (5 s) instead of
    # making the first TikTok link wait for yt-dlp timeouts.
    from services.tiktok_fallback import check_reachable

    await check_reachable()

    if settings.fast_stream_enabled:
        logger.info(
            "Fast stream: ENABLED (%d Piped + %d Invidious instances)",
            len(settings.piped_instance_list()),
            len(settings.invidious_instance_list()),
        )
    else:
        logger.info("Fast stream: DISABLED")


async def main() -> None:
    """Configure everything and run the bot until interrupted."""
    # 1. Logging first, so every later step is logged
    setup_logging()

    # 2. Validate secrets (BOT_TOKEN / ADMIN_ID)
    try:
        settings.validate()
    except RuntimeError as exc:
        logger.critical("%s", exc)
        sys.exit(1)

    # 3. Load translation files
    translator.load()

    # 4. Create DB tables
    await init_db()
    # Hide credentials — a PostgreSQL/Supabase URL embeds the DB password.
    _db_display = settings.database_url
    if "@" in _db_display and "://" in _db_display:
        _db_display = (
            _db_display.split("://", 1)[0]
            + "://***@"
            + _db_display.rsplit("@", 1)[-1]
        )
    logger.info("Database ready: %s", _db_display)

    # 5. Bot + dispatcher
    #    Official Telegram Bot API by default (50 MB upload limit). A local
    #    telegram-bot-api server (BOT_API_URL) allows uploads up to 2 GB.
    if settings.bot_api_url:
        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.client.telegram import TelegramAPIServer

        session = AiohttpSession(
            api=TelegramAPIServer.from_base(settings.bot_api_url, is_local=True)
        )
        logger.info("Using local Bot API server: %s", settings.bot_api_url)
        bot = Bot(
            token=settings.bot_token,
            session=session,
            default=DefaultBotProperties(parse_mode=None),
        )
    else:
        bot = Bot(
            token=settings.bot_token,
            default=DefaultBotProperties(parse_mode=None),
        )
    # Stale "query is too old" callback answers must not abort handlers.
    bot.session.middleware(IgnoreStaleCallbackAnswer())

    dp = Dispatcher(storage=MemoryStorage())

    # 6. Middlewares (anti-spam, user registration, i18n) and handlers
    register_middlewares(dp)
    register_handlers(dp)

    # 6a. Global error handler (FIX 4): records users who blocked the bot.
    dp.errors.register(on_error)

    # 7. Long-polling loop
    cleanup_task: asyncio.Task | None = None
    weekly_task: asyncio.Task | None = None
    backup_task: asyncio.Task | None = None
    health_task: asyncio.Task | None = None
    report_task: asyncio.Task | None = None
    try:
        await on_startup(bot)

        # 7a. Start the background cleanup worker.
        #     It deletes files older than 5 hours and keeps at most 20 files
        #     in the downloads folder (see services/cleanup.py).
        cleanup_task = asyncio.create_task(cleanup_worker())
        logger.info("Cleanup worker scheduled")

        # 7a-2. Weekly "top of the week" broadcast (Mondays 10:00 Tashkent).
        weekly_task = asyncio.create_task(weekly_chart_worker(bot))

        # 7a-3. Daily database backup to the admin (04:00 Tashkent).
        backup_task = asyncio.create_task(backup_worker(bot))

        # 7a-4. Health watch: YouTube cookies / sign-in wall -> admin alert.
        health_task = asyncio.create_task(health_worker(bot))

        # 7a-5. Daily report to the admin (09:00 Tashkent).
        report_task = asyncio.create_task(report_worker(bot))

        # 7b. Start polling
        logger.info("Starting polling...")
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
        )
    finally:
        # Stop the background workers gracefully
        for task in (weekly_task, backup_task, health_task, report_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if cleanup_task is not None:
            cleanup_task.cancel()
            try:
                await cleanup_task
            except asyncio.CancelledError:
                pass
            logger.info("Cleanup worker stopped")

        # Graceful shutdown: close DB pool and HTTP session
        await close_db()
        await bot.session.close()
        logger.info("Bot stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
    # SystemExit (e.g. missing BOT_TOKEN) propagates with its exit code