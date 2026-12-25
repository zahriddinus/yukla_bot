"""
config.py — central configuration of the bot.

All secrets are loaded from the `.env` file (python-dotenv).
Never commit the real `.env` file to version control.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

# Load variables from .env into the process environment.
# `encoding` is explicit so non-ASCII values survive on Windows
# (where the implicit default codec is NOT UTF-8).
load_dotenv(encoding="utf-8")

# Default public instances used when the env override is empty.
# Kept here (not in services/fast_stream.py) to avoid a circular import:
# services/* modules import `settings` from this module.
DEFAULT_PIPED_INSTANCES: tuple[str, ...] = (
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
    "https://pipedapi.reallyaweso.me",
    "https://pipedapi.astartes.nl",
    "https://pipedapi.moomoo.me",
    "https://pipedapi.projectsegfau.lt",
)
DEFAULT_INVIDIOUS_INSTANCES: tuple[str, ...] = (
    "https://invidious.protokolla.fi",
    "https://inv.nadeko.net",
    "https://invidious.fdn.fr",
    "https://yewtu.be",
    "https://iv.ggtyler.dev",
    "https://invidious.privacyredirect.com",
    "https://invidious.perennialte.ch",
)


def _int(name: str, default: int) -> int:
    """Read an integer environment variable, falling back to `default`."""
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    """Read a float environment variable, falling back to `default`."""
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    """Read a boolean environment variable, falling back to `default`."""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    """
    Application settings assembled from environment variables.

    Not frozen: `bot_username` is resolved at startup from bot.get_me()
    when it is not provided through the environment (see bot.py).
    """

    # Telegram
    bot_token: str = os.getenv("BOT_TOKEN", "")
    # Optional local telegram-bot-api server. When set, the bot uses it
    # instead of the official Telegram API (removes the 50 MB upload limit,
    # up to 2 GB). Example: http://localhost:8081
    bot_api_url: str = os.getenv("BOT_API_URL", "")
    admin_id: int = field(default_factory=lambda: _int("ADMIN_ID", 0))
    bot_username: Optional[str] = os.getenv("BOT_USERNAME") or None

    # Database
    database_url: str = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///data/bot.db")

    # Files / downloads
    cookies_file: str = os.getenv("COOKIES_FILE", "./cookies.txt")
    download_dir: str = os.getenv("DOWNLOAD_DIR", "./downloads")
    max_file_size_mb: int = field(default_factory=lambda: _int("MAX_FILE_SIZE_MB", 49))
    # Explicit path to the ffmpeg binary/folder. Leave empty to use PATH.
    ffmpeg_location: str = os.getenv("FFMPEG_LOCATION", "")

    # Queue / limits
    max_concurrent_downloads: int = field(
        default_factory=lambda: _int("MAX_CONCURRENT_DOWNLOADS", 3)
    )
    throttle_seconds: float = field(
        default_factory=lambda: _float("THROTTLE_SECONDS", 0.3)
    )
    # How many DASH/HLS fragments yt-dlp downloads in parallel. Higher is
    # usually faster (8-16); 0 falls back to yt-dlp's own default.
    concurrent_fragments: int = field(
        default_factory=lambda: _int("CONCURRENT_FRAGMENTS", 16)
    )

    # JavaScript runtimes yt-dlp may use to solve YouTube's "n challenge".
    # Without one, YouTube serves only storyboard images ("Requested format is
    # not available"). Comma-separated: deno, node, bun, quickjs. Requires the
    # `yt-dlp-ejs` package (see requirements.txt).
    js_runtimes: str = os.getenv("JS_RUNTIMES", "deno,node")

    # Optional Redis
    redis_url: str = os.getenv("REDIS_URL", "")

    # Optional YouTube Data API v3 key. When set, music search uses the fast
    # official API (200-500 ms) instead of yt-dlp (~3-8 s). Free tier gives
    # 10,000 quota units/day (~100 searches/day, 100 units per search).
    youtube_api_key: str = os.getenv("YOUTUBE_API_KEY", "")

    # Google Cloud Speech-to-Text API key (your own project, billing on).
    # When set, a short voice message that is not a song ("Yulduz") is
    # transcribed and searched. Empty = voice messages go to Shazam only.
    # SPEECH_DAILY_LIMIT (default 150) caps requests per day to cap the cost.
    google_speech_key: str = os.getenv("GOOGLE_SPEECH_KEY", "")

    # Proxy used ONLY for YouTube (yt-dlp). YouTube answers "Sign in to
    # confirm you're not a bot" to datacenter IPs (Oracle, AWS, ...); a local
    # Cloudflare WARP proxy (scripts/setup_warp.sh) gives it a clean IP.
    # Example: socks5://127.0.0.1:40000. Empty = direct connection.
    youtube_proxy: str = os.getenv("YOUTUBE_PROXY", "")

    # Fast audio stream path (Piped / Invidious). When enabled, the music
    # search pick flow resolves a direct audio URL (200-500 ms) and downloads
    # it with aiohttp, skipping yt-dlp's slow metadata extraction.
    fast_stream_enabled: bool = field(
        default_factory=lambda: _bool("FAST_STREAM_ENABLED", True)
    )
    # Comma-separated instance overrides. Empty -> built-in defaults.
    piped_instances: str = os.getenv("PIPED_INSTANCES", "")
    invidious_instances: str = os.getenv("INVIDIOUS_INSTANCES", "")

    # cobalt.tools fast audio resolver (tried before Piped / Invidious).
    cobalt_enabled: bool = field(
        default_factory=lambda: _bool("COBALT_ENABLED", True)
    )
    cobalt_instances: str = os.getenv("COBALT_INSTANCES", "")

    # Snapchat: try to resolve the unwatermarked CDN URL (experimental).
    snapchat_no_watermark: bool = field(
        default_factory=lambda: _bool("SNAPCHAT_NO_WATERMARK", True)
    )

    # Logging
    log_level: str = os.getenv("LOG_LEVEL", "INFO")

    # Supported bot languages (ISO codes, must match files in locales/)
    supported_languages: tuple[str, ...] = ("uz", "ru", "en")
    default_language: str = "uz"

    @property
    def cookies_path(self) -> Optional[Path]:
        """Return cookies file path if it exists, otherwise None."""
        path = Path(self.cookies_file)
        return path if path.exists() else None

    @property
    def download_path(self) -> Path:
        """Return (and create) the download directory."""
        path = Path(self.download_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def max_file_size_bytes(self) -> int:
        """Max upload size in bytes according to MAX_FILE_SIZE_MB."""
        return self.max_file_size_mb * 1024 * 1024

    def piped_instance_list(self) -> tuple[str, ...]:
        """Piped instances (env override, else built-in defaults)."""
        raw = self.piped_instances.strip()
        if raw:
            return tuple(s.strip().rstrip("/") for s in raw.split(",") if s.strip())
        return DEFAULT_PIPED_INSTANCES

    def invidious_instance_list(self) -> tuple[str, ...]:
        """Invidious instances (env override, else built-in defaults)."""
        raw = self.invidious_instances.strip()
        if raw:
            return tuple(s.strip().rstrip("/") for s in raw.split(",") if s.strip())
        return DEFAULT_INVIDIOUS_INSTANCES

    def cobalt_instance_list(self) -> tuple[str, ...]:
        """cobalt instances (env override, else built-in defaults)."""
        raw = self.cobalt_instances.strip()
        if raw:
            return tuple(s.strip().rstrip("/") for s in raw.split(",") if s.strip())
        from services.cobalt import DEFAULT_COBALT_INSTANCES

        return DEFAULT_COBALT_INSTANCES

    def validate(self) -> None:
        """Raise a clear error when required settings are missing."""
        if not self.bot_token:
            raise RuntimeError(
                "BOT_TOKEN is not set. Create a bot with @BotFather "
                "and put the token into the .env file."
            )
        if self.admin_id <= 0:
            raise RuntimeError(
                "ADMIN_ID is not set. Get your numeric ID from @userinfobot "
                "and put it into the .env file."
            )
        url = self.database_url
        if not (url.startswith("sqlite+aiosqlite://")
                or url.startswith("postgresql+asyncpg://")):
            raise RuntimeError(
                "DATABASE_URL has an unsupported driver. "
                "Use 'sqlite+aiosqlite:///...' or "
                "'postgresql+asyncpg://USER:PASS@HOST:PORT/DB'. "
                "If you copied 'postgresql://...', add '+asyncpg' after 'postgresql'."
            )


# Global settings instance used across the whole project
settings = Settings()
