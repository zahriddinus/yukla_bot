"""
middlewares/__init__.py — middlewares package.

Registration order matters: user_check runs first (registers the user),
then throttling (anti-spam), then i18n (attaches the `_` translator).
"""

from middlewares.i18n import I18nMiddleware, invalidate_language_cache, translator
from middlewares.throttling import ThrottlingMiddleware
from middlewares.user_check import UserCheckMiddleware

__all__ = [
    "I18nMiddleware",
    "ThrottlingMiddleware",
    "UserCheckMiddleware",
    "translator",
    "invalidate_language_cache",
]
