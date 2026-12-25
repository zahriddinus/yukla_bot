"""
services/health.py — watch the things that silently break the bot and tell
the admin before users notice.

YouTube cookies (the main risk): YouTube answers datacenter IPs with
"Sign in to confirm you're not a bot" unless cookies.txt holds a logged-in
session. Those sessions expire or get revoked, and then every YouTube
download fails. Three signals, one alert channel:

  * live errors — the downloader calls `note_youtube_error()` when a real
    download hits the sign-in wall (alerted within a minute);
  * a probe — every PROBE_EVERY hours one metadata-only extraction of a
    stable video, with the same cookies / proxy as real downloads;
  * the cookie file itself — login cookies missing, or expiring within
    EXPIRY_WARN_DAYS.

Alerts are throttled (one per ALERT_EVERY hours per problem, persisted in
bot_state so restarts don't re-alert) and a "recovered" note follows once
the probe passes again.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from config import settings
from database import AsyncSessionLocal, crud
from middlewares.i18n import resolve_language, translator

logger = logging.getLogger(__name__)

PROBE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"   # "Me at the zoo": never removed
PROBE_EVERY = 12 * 3600
ALERT_EVERY = 6 * 3600
EXPIRY_WARN_DAYS = 10
_LOOP_SECONDS = 60
_PROBE_TIMEOUT = 120

# Cookies that make up a logged-in Google / YouTube session.
_LOGIN_COOKIES = ("__Secure-3PSID", "__Secure-1PSID", "SID", "LOGIN_INFO")
# Error text that means "the session is gone", not "this video is broken".
_SIGN_IN_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "cookies are no longer valid",
    "use --cookies",
    "login required",
)

_STATE_ALERT = "yt_alert"          # "<epoch>:<kind>" of the last alert
_STATE_PROBE = "yt_probe_last"     # epoch of the last probe

_live_error: Optional[str] = None  # set by the downloader, consumed by the worker


def is_sign_in_error(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in _SIGN_IN_MARKERS)


def note_youtube_error(text: str) -> None:
    """Called by the downloader on a failed YouTube download (cheap, sync)."""
    global _live_error
    if is_sign_in_error(text):
        _live_error = (text or "")[:300]


# --------------------------------------------------------------------------- #
# Cookie file
# --------------------------------------------------------------------------- #
@dataclass
class CookieStatus:
    present: bool               # cookies.txt exists
    logged_in: bool             # holds at least one login cookie
    days_left: Optional[float]  # until the first login cookie expires


def cookie_status(path: Optional[Path] = None) -> CookieStatus:
    """Read cookies.txt (Netscape format, "#HttpOnly_" lines included)."""
    path = path or settings.cookies_path
    if path is None or not path.exists():
        return CookieStatus(False, False, None)
    expiries: list[int] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain, name, expiry = parts[0], parts[5], parts[4]
            if name in _LOGIN_COOKIES and ("youtube.com" in domain or "google.com" in domain):
                try:
                    value = int(float(expiry))
                except ValueError:
                    continue
                if value > 0:                   # 0 = session cookie
                    expiries.append(value)
    except OSError:
        logger.exception("health: cannot read %s", path)
        return CookieStatus(True, False, None)
    if not expiries:
        return CookieStatus(True, False, None)
    return CookieStatus(True, True, (min(expiries) - time.time()) / 86400)


# --------------------------------------------------------------------------- #
# Probe
# --------------------------------------------------------------------------- #
def _probe_sync() -> Optional[str]:
    """None when YouTube answers normally, else the error text."""
    import yt_dlp

    from services.downloader import Downloader

    downloader = Downloader()
    opts: dict[str, Any] = downloader._base_opts()
    downloader._maybe_add_impersonate(opts, "youtube")
    opts.update({"skip_download": True, "quiet": True, "no_warnings": True,
                 "noplaylist": True})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(PROBE_URL, download=False)
        return None if info and info.get("formats") else "no formats returned"
    except Exception as exc:  # noqa: BLE001 - any failure is a finding
        return str(exc)[:300]


async def probe_youtube() -> Optional[str]:
    try:
        return await asyncio.wait_for(asyncio.to_thread(_probe_sync), _PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        return "probe timed out"


# --------------------------------------------------------------------------- #
# Alerts
# --------------------------------------------------------------------------- #
async def _get(key: str) -> str:
    async with AsyncSessionLocal() as session:
        return await crud.get_state(session, key) or ""


async def _set(key: str, value: str) -> None:
    async with AsyncSessionLocal() as session:
        await crud.set_state(session, key, value)


async def _send_admin(bot: Any, key: str, **kwargs: Any) -> None:
    if settings.admin_id <= 0:
        return
    language = await resolve_language(settings.admin_id)
    await bot.send_message(settings.admin_id, translator.t(language, key, **kwargs),
                           parse_mode=None)


async def _alert(bot: Any, kind: str, key: str, **kwargs: Any) -> None:
    """Send `key` unless the same problem was reported < ALERT_EVERY ago."""
    last = await _get(_STATE_ALERT)
    when, _sep, last_kind = last.partition(":")
    if last_kind == kind and when.isdigit() and time.time() - int(when) < ALERT_EVERY:
        return
    await _send_admin(bot, key, **kwargs)
    await _set(_STATE_ALERT, f"{int(time.time())}:{kind}")
    logger.warning("health: admin alerted (%s)", kind)


async def _recovered(bot: Any) -> None:
    last = await _get(_STATE_ALERT)
    if last and not last.endswith(":ok"):
        kind = last.partition(":")[2]
        if kind in ("signin", "probe"):
            await _send_admin(bot, "health_yt_recovered")
            await _set(_STATE_ALERT, f"{int(time.time())}:ok")


async def check_cookies(bot: Any) -> CookieStatus:
    status = cookie_status()
    if status.present and not status.logged_in:
        await _alert(bot, "nologin", "health_cookies_nologin")
    elif status.days_left is not None and status.days_left < EXPIRY_WARN_DAYS:
        await _alert(bot, "expiring", "health_cookies_expiring",
                     days=max(0, int(status.days_left)))
    return status


async def run_probe(bot: Any) -> Optional[str]:
    """Probe now, alert / clear accordingly; returns the error (None = OK)."""
    error = await probe_youtube()
    await _set(_STATE_PROBE, str(int(time.time())))
    if error is None:
        logger.info("health: YouTube probe OK")
        await _recovered(bot)
    elif is_sign_in_error(error):
        await _alert(bot, "signin", "health_yt_signin", error=error[:200])
    else:
        logger.warning("health: YouTube probe failed: %s", error)
        await _alert(bot, "probe", "health_yt_probe_failed", error=error[:200])
    return error


async def health_worker(bot: Any) -> None:
    """Background loop: live sign-in errors, periodic probe, cookie expiry."""
    global _live_error
    logger.info("Health worker started (YouTube probe every %d h)", PROBE_EVERY // 3600)
    await asyncio.sleep(120)                      # let startup settle
    while True:
        try:
            if _live_error is not None:
                error, _live_error = _live_error, None
                await _alert(bot, "signin", "health_yt_signin", error=error[:200])
            last = await _get(_STATE_PROBE)
            if not last.isdigit() or time.time() - int(last) >= PROBE_EVERY:
                await check_cookies(bot)
                await run_probe(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never kill the worker
            logger.exception("Health worker error")
        await asyncio.sleep(_LOOP_SECONDS)


__all__ = [
    "health_worker", "note_youtube_error", "is_sign_in_error", "cookie_status",
    "probe_youtube", "run_probe", "check_cookies", "CookieStatus",
]
