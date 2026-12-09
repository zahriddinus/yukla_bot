"""
handlers/__init__.py — handler registration.

Registration order matters: routers placed earlier win when several
handlers could match the same update.
"""

from __future__ import annotations

from aiogram import Dispatcher

from handlers import (
    admin,
    admin_analytics,
    audio_tools,
    discover,
    download,
    effects,
    inline,
    menu_commands,
    quiz,
    search,
    settings,
    shazam,
    start,
)


def register_handlers(dp: Dispatcher) -> None:
    """
    Register every router on the dispatcher.

    Order:
        1. start         — /start, /help, language buttons
        2. admin         — admin panel + FSM flows (state-filtered)
        3. settings      — /settings, reply-keyboard buttons, settings callbacks
        4. menu_commands — /my, /playlist, /round, /top, /new, /cancel
        5. download      — messages containing a media link
        6. search        — free text (song / artist name) → YouTube search
        7. effects       — audio / video / video note → effect keyboard
        8. shazam        — voice / audio / video / video note recognition

    `effects` is registered BEFORE `shazam` on purpose: it must catch
    audio / video / video_note messages first so the effect keyboard is shown.
    Shazam still handles voice messages (and any media not claimed above).
    """
    dp.include_router(start.router)
    dp.include_router(admin.router)
    dp.include_router(admin_analytics.router)  # <-- faollik, top, profil, Excel
    dp.include_router(settings.router)
    dp.include_router(menu_commands.router)  # <-- /my, /round, /top, ...
    dp.include_router(discover.router)  # <-- /mood, /foryou
    dp.include_router(quiz.router)      # <-- /quiz, /quiztop
    dp.include_router(download.router)
    dp.include_router(audio_tools.router)  # <-- audio ostidagi asboblar menyusi
    dp.include_router(search.router)   # <-- matnli xabarlar uchun
    dp.include_router(effects.router)  # <-- audio / video effektlari
    dp.include_router(shazam.router)   # <-- voice / media recognition
    dp.include_router(inline.router)   # <-- "@bot qo'shiq nomi" inline rejim


def register_middlewares(dp: Dispatcher) -> None:
    """
    Attach global middlewares to the message and callback_query observers.

    Order:
        1. throttling — cheap anti-spam check (no DB access)
        2. user_check — registers the user, blocks banned accounts
        3. i18n       — resolves the language and injects `_`
    """
    from config import settings as app_settings
    from middlewares import I18nMiddleware, ThrottlingMiddleware, UserCheckMiddleware

    for observer in (dp.message, dp.callback_query):
        observer.outer_middleware(ThrottlingMiddleware(app_settings.throttle_seconds))
        observer.outer_middleware(UserCheckMiddleware())
        observer.outer_middleware(I18nMiddleware())


__all__ = ["register_handlers", "register_middlewares"]