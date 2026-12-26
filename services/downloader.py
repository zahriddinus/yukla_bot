"""
services/downloader.py — yt-dlp based media downloader.

Supports: Instagram, TikTok, YouTube / Shorts, Snapchat, Likee, Pinterest.

Design notes:
  * yt-dlp is a *blocking* library, so every call runs in a worker thread
    via `asyncio.to_thread()` — the bot stays responsive for other users.
  * A `asyncio.Semaphore` limits how many downloads run at the same time
    (task queue requirement).
  * Cookies file (cookies.txt) is used for Instagram / YouTube when present.
  * Speed: parallel fragment downloads + HTTP chunking for maximum throughput.
  * Audio: fastest native stream (m4a/webm) — NO MP3 conversion. Cover art is
    DISABLED to avoid Telegram showing it behind the play button.
  * Video: 720p, up to 50 MB (standard Telegram Bot API limit). Cover art is
    downloaded and passed to Telegram by the handler for a nice preview.
  * TikTok / Snapchat: TLS impersonation via curl_cffi to bypass SSL blocks.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import aiohttp
import yt_dlp
# FIX: ImpersonateTarget object (not a string) is required by yt-dlp.
from yt_dlp.networking.impersonate import ImpersonateTarget

from config import settings
from services import health
from services import audio_utils
from services import gallery
from services.tiktok_fallback import is_network_error
from utils.url_utils import extract_youtube_video_id

logger = logging.getLogger(__name__)

# yt-dlp's cache (YouTube player + solved JS challenges). Under data/ (not in
# git); yt-dlp creates the directory on first write.
_YTDLP_CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "ytdlp-cache"

# Characters that are not allowed in a Windows / POSIX file name.
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Ordered list of impersonation targets to try. The first one that the
# installed yt-dlp / curl_cffi actually supports is used.
#
# Why these specific targets (in this order):
#   1. Chrome-131 Android-14 — TikTok is mobile-first; Android Chrome is
#      the most reliable for TikTok's bot detection.
#   2. Safari-18.0 iOS-18.0 — second mobile fallback (iOS Safari).
#   3. Chrome-136 Macos-15  — recent desktop Chrome (Snapchat / Instagram).
#   4. Chrome-133 Macos-15  — one version back, in case 136 is dropped.
#   5. Firefox-133 Macos-14 — non-Chromium fallback.
_IMPERSONATE_CANDIDATES: tuple[ImpersonateTarget, ...] = (
    ImpersonateTarget(client="chrome", version="131", os="android", os_version="14"),
    ImpersonateTarget(client="safari", version="18.0", os="ios", os_version="18.0"),
    ImpersonateTarget(client="chrome", version="136", os="macos", os_version="15"),
    ImpersonateTarget(client="chrome", version="133", os="macos", os_version="15"),
    ImpersonateTarget(client="firefox", version="133", os="macos", os_version="14"),
)


def _pick_impersonate_target() -> Optional[ImpersonateTarget]:
    """
    Return the first available ImpersonateTarget from the candidate list.

    Uses yt-dlp's own availability check, so it stays correct when the
    user upgrades curl_cffi / yt-dlp. Returns None when nothing is
    available (in which case the download runs without impersonation).

    NOTE: `_impersonate_target_available` is an *instance* method (it checks
    the request handlers of a YoutubeDL instance), so a throwaway instance is
    required — calling it unbound makes the candidate bind to `self` and
    raises TypeError for every target.
    """
    from yt_dlp import YoutubeDL

    try:
        ydl = YoutubeDL({"quiet": True, "no_warnings": True})
    except Exception as exc:  # noqa: BLE001 - never let this break import
        logger.debug("Could not build YoutubeDL for impersonate check: %s", exc)
        return None

    for candidate in _IMPERSONATE_CANDIDATES:
        try:
            if ydl._impersonate_target_available(candidate):
                logger.info("Impersonate target selected: %s", candidate)
                return candidate
            logger.debug("Impersonate target NOT available: %s", candidate)
        except Exception as exc:  # noqa: BLE001 - availability check may raise
            logger.debug("Impersonate check failed for %s: %s", candidate, exc)
    logger.warning(
        "No impersonate target available — TikTok / Snapchat may fail. "
        "Install or upgrade curl_cffi: pip install --upgrade curl_cffi"
    )
    return None


# Resolve once at import time.
_DEFAULT_IMPERSONATE: Optional[ImpersonateTarget] = _pick_impersonate_target()

# Platforms whose TLS fingerprint needs to look like a real browser.
# YouTube / Pinterest / Threads use cookies and are fine without it —
# applying impersonate there slows down or blocks metadata fetch.
_IMPERSONATE_PLATFORMS: frozenset[str] = frozenset(
    {"tiktok", "snapchat", "instagram"}
)


def _safe_filename(name: str, fallback: str) -> str:
    """Return a filesystem-safe file name (without extension)."""
    cleaned = _BAD_CHARS.sub("_", name or "").strip(". ")
    return (cleaned or fallback)[:80]


def _unique_suffix() -> str:
    """Short unique suffix used to avoid two concurrent downloads colliding."""
    return uuid.uuid4().hex[:8]


class DownloadError(Exception):
    """Raised when a download fails. `key` points to a locale message key."""

    def __init__(self, key: str = "download_failed", detail: str = "") -> None:
        super().__init__(detail or key)
        self.key = key
        self.detail = detail


# Simple regular-expression based platform detection ------------------------- #
PLATFORM_PATTERNS: dict[str, tuple[str, ...]] = {
    "instagram": ("instagram.com", "instagr.am"),
    "tiktok": ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com"),
    "youtube": ("youtube.com", "youtu.be", "music.youtube.com"),
    "snapchat": ("snapchat.com", "snap.app"),
    "likee": ("likee.video", "likee.com", "l.likee.video"),
    "pinterest": ("pinterest.com", "pin.it", "ru.pinterest.com"),
    "threads": ("threads.net", "threads.com"),
}


# Platforms whose web downloads usually carry a burned-in watermark.
# Their format selector asks yt-dlp for a "watermark-free" stream first.
WATERMARK_PLATFORMS: frozenset[str] = frozenset({"tiktok", "snapchat", "likee"})

# Platforms without an audio-only stream: audio downloads extract the sound
# track from the video with ffmpeg (see _audio_opts).
AUDIO_EXTRACT_PLATFORMS: frozenset[str] = frozenset(
    {"tiktok", "snapchat", "likee", "pinterest", "threads"}
)

# Format selectors ---------------------------------------------------------- #
# Watermark platforms: prefer any stream that is NOT tagged as a watermark.
_FORMAT_NO_WATERMARK = (
    "best[format_id!*=watermark]/"
    "best[format_note!*=watermark]/"
    "best"
)

# Everything else: highest quality that fits under the 50 MB limit,
# MP4 first, up to 720p. Smaller heights are tried first because they
# download and merge faster while still looking good on Telegram.
_FORMAT_UNDER_50MB = (
    "best[height<=720][filesize<50M][ext=mp4]/"
    # YouTube often only reports an approximate size ("≈7.5MiB") for the
    # muxed 360p stream; without this line it is skipped and we fall into a
    # DASH merge below.
    "best[height<=720][filesize_approx<50M][ext=mp4]/"
    "best[height<=720][filesize<50M]/"
    "best[filesize<50M][ext=mp4]/"
    "best[filesize<50M]/"
    # mp4 video + m4a audio merge cleanly into mp4; opus-in-mp4 fails on the
    # server's older ffmpeg ("Stream #1:0 -> #0:1 (copy)").
    # H.264 first: AV1 does not play on many older phones.
    "bestvideo[height<=720][vcodec^=avc1]+bestaudio[ext=m4a]/"
    "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
    "bestvideo[height<=720]+bestaudio/"
    "best"
)


# User-picked YouTube quality ("240" ... "720", "best"): the highest quality
# AT OR BELOW the choice whose video + audio TOGETHER fit Telegram's limit.
# yt-dlp's text selectors cannot add two sizes (a 25-min video's audio alone
# is ~25 MB), so this is a small selector function (yt-dlp accepts a callable
# as "format"). H.264 only: plays on every phone and merges into mp4.
VIDEO_QUALITIES = ("240", "360", "480", "720", "best")
_BEST_HEIGHT = 1080
_QUALITY_BUDGET = 48 * 1024 * 1024        # under the 49 MiB max_filesize


def _fmt_size(fmt: dict[str, Any], duration: float) -> Optional[float]:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size:
        return float(size)
    tbr = fmt.get("tbr")
    return float(tbr) * 125 * duration if tbr and duration else None


def quality_format(quality: Optional[str]) -> Optional[Any]:
    """yt-dlp format selector (callable) for a user-picked quality; None = default."""
    if quality not in VIDEO_QUALITIES:
        return None
    max_height = _BEST_HEIGHT if quality == "best" else int(quality)

    def select(ctx: dict[str, Any]) -> Any:
        formats = [f for f in ctx.get("formats") or [] if f.get("url") or f.get("fragments")]
        duration = max((float(f.get("duration") or 0) for f in formats), default=0.0)

        def is_video_only(f: dict[str, Any]) -> bool:
            return f.get("acodec") == "none" and f.get("vcodec") not in (None, "none")

        audios = [f for f in formats if f.get("vcodec") == "none"
                  and f.get("acodec") not in (None, "none") and f.get("ext") == "m4a"]
        audios.sort(key=lambda f: float(f.get("abr") or f.get("tbr") or 0), reverse=True)
        videos = [f for f in formats if is_video_only(f)
                  and str(f.get("vcodec", "")).startswith("avc1")
                  and 0 < int(f.get("height") or 0) <= max_height]
        videos.sort(key=lambda f: (int(f.get("height") or 0), float(f.get("tbr") or 0)),
                    reverse=True)
        muxed = [f for f in formats if f.get("vcodec") not in (None, "none")
                 and f.get("acodec") not in (None, "none") and f.get("ext") == "mp4"
                 and 0 < int(f.get("height") or 0) <= max_height]

        def merged(v: dict[str, Any], a: dict[str, Any]) -> dict[str, Any]:
            return {
                "format_id": f"{v['format_id']}+{a['format_id']}",
                "ext": "mp4",
                "requested_formats": [v, a],
                "protocol": f"{v.get('protocol')}+{a.get('protocol')}",
                # What yt-dlp's own merge would copy over (result height etc.).
                "height": v.get("height"), "width": v.get("width"), "fps": v.get("fps"),
                "vcodec": v.get("vcodec"), "acodec": a.get("acodec"),
                "dynamic_range": v.get("dynamic_range"),
            }

        # (height, candidate) pairs that fit, best first.
        fits: list[tuple[int, float, dict[str, Any]]] = []
        for v in videos:
            vs = _fmt_size(v, duration)
            for a in audios:                      # best audio that still fits
                as_ = _fmt_size(a, duration)
                if vs is not None and as_ is not None and vs + as_ <= _QUALITY_BUDGET:
                    fits.append((int(v["height"]), vs + as_, merged(v, a)))
                    break
        for m in muxed:
            ms = _fmt_size(m, duration)
            if ms is not None and ms <= _QUALITY_BUDGET:
                fits.append((int(m["height"]), ms, m))
        if fits:
            fits.sort(key=lambda t: (t[0], t[1]), reverse=True)
            yield fits[0][2]
            return
        # Nothing fits: smallest pair (the size limit then reports "too big").
        if videos and audios:
            v = min(videos, key=lambda f: _fmt_size(f, duration) or float("inf"))
            a = min(audios, key=lambda f: _fmt_size(f, duration) or float("inf"))
            yield merged(v, a)
        elif muxed:
            yield min(muxed, key=lambda f: _fmt_size(f, duration) or float("inf"))

    return select


def detect_platform(url: str) -> str:
    """
    Detect which platform a URL belongs to.

    Args:
        url: raw text sent by the user.

    Returns:
        One of: instagram, tiktok, youtube, snapchat, likee, pinterest, other.
    """
    lowered = url.lower()
    for platform, domains in PLATFORM_PATTERNS.items():
        if any(domain in lowered for domain in domains):
            return platform
    return "other"


def is_url(text: str) -> bool:
    """Very small URL check — the bot accepts plain links from users."""
    if not text:
        return False
    t = text.strip().lower()
    return t.startswith(("http://", "https://", "www.")) or any(
        domain in t for domains in PLATFORM_PATTERNS.values() for domain in domains
    )


@dataclass
class DownloadResult:
    """Result of a successful download."""

    file_path: Path
    platform: str
    content_type: str  # video / audio / image
    title: str = ""
    duration: float = 0.0
    filesize: int = 0
    webpage_url: str = ""
    performer: str = ""
    extra_files: list[Path] = field(default_factory=list)
    # True when the platform could only provide a watermarked version
    # (used to notify the user with a localized fallback message).
    watermarked: bool = False
    # Delivered video height (0 = unknown / not a video).
    height: int = 0


class Downloader:
    """
    Async wrapper around yt-dlp with a concurrency-limiting task queue.

        downloader = Downloader()
        result = await downloader.download("https://...", "tiktok")
    """

    def __init__(self, max_concurrent: Optional[int] = None) -> None:
        """Create the semaphore used as a simple asyncio task queue."""
        self._semaphore = asyncio.Semaphore(
            max_concurrent or settings.max_concurrent_downloads
        )
        self._out_dir: Path = settings.download_path
        # FIX 6: tiny per-URL metadata cache so repeated probes (double taps,
        # the "Video / Audio" flow, slideshow probe + download) do not each pay for a
        # fresh yt-dlp extract_info round-trip.
        self._meta_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._meta_ttl = 60.0  # seconds
        # YouTube prefetch (see `prefetch`): url -> (monotonic ts, live YoutubeDL,
        # extracted info). The SAME YoutubeDL must download — a fresh instance
        # gets HTTP 403 on the stream URLs (they are bound to its session).
        self._prefetched: dict[str, tuple[float, Any, dict[str, Any]]] = {}
        self._prefetch_tasks: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------ #
    # Option builders
    # ------------------------------------------------------------------ #
    def _base_opts(self) -> dict[str, Any]:
        """
        Options shared by every download call.

        Speed optimizations:
          * concurrent_fragment_downloads — download video fragments in parallel
            (2-3× faster on YouTube / Instagram).
          * http_chunk_size — request media in 1 MB chunks instead of one
            giant range (keeps the connection busy).
          * buffersize / noresizebuffer — 1 MB buffer, no reallocations.
          * impersonate — NOT set here; added per-platform by
            `_maybe_add_impersonate` only for TikTok / Snapchat / Instagram.
        """
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 10,
            "nocheckcertificate": False,
            "geo_bypass": True,
            # ---- SPEED: parallel fragments & bigger buffers ------------ #
            "http_chunk_size": 1 * 1024 * 1024,   # 1 MB chunks (was 5 MB —
                                                  # smaller avoids the
                                                  # "conflicting range" bug)
            "buffersize": 1 * 1024 * 1024,        # 1 MB buffer (was 2 MB)
            "noresizebuffer": True,               # don't resize buffer
            # ------------------------------------------------------------ #
            # Never run external programs other than ffmpeg
            "postprocessor_hooks": [],
            # Persistent cache for YouTube player / JS-challenge results
            # (~2-3 s faster per YouTube request). The service user has no
            # writable ~/.cache, so keep it next to the database.
            "cachedir": str(_YTDLP_CACHE_DIR),
        }
        # ffmpeg: use an explicit path only when it actually exists,
        # otherwise let yt-dlp find ffmpeg on PATH (Linux).
        # Parallel DASH/HLS fragments (CONCURRENT_FRAGMENTS in .env); 0 = yt-dlp default.
        if settings.concurrent_fragments > 0:
            opts["concurrent_fragment_downloads"] = settings.concurrent_fragments
        if settings.ffmpeg_location and Path(settings.ffmpeg_location).exists():
            opts["ffmpeg_location"] = settings.ffmpeg_location
        # JS runtimes for YouTube's "n challenge" (deno / node / ...).
        runtimes = [
            r.strip().lower() for r in settings.js_runtimes.split(",") if r.strip()
        ]
        if runtimes:
            opts["js_runtimes"] = {r: {} for r in runtimes}
        # Cookies for Instagram / YouTube (age restricted / private content)
        cookies = settings.cookies_path
        if cookies:
            opts["cookiefile"] = str(cookies)
        return opts

    def _maybe_add_impersonate(
        self, opts: dict[str, Any], platform: str
    ) -> None:
        """Per-platform network options: TLS impersonation, YouTube proxy."""
        if _DEFAULT_IMPERSONATE is not None and platform in _IMPERSONATE_PLATFORMS:
            opts["impersonate"] = _DEFAULT_IMPERSONATE
        if platform == "youtube" and settings.youtube_proxy:
            opts["proxy"] = settings.youtube_proxy

    def _video_opts(
        self, unique_name: str, platform: str = "", quality: Optional[str] = None
    ) -> dict[str, Any]:
        """
        Options for merging best video + best audio into MP4.

        The format selector depends on the platform:

        * TikTok / Snapchat / Likee — prefer a stream without a burned-in
          watermark (`format_id` / `format_note` must not contain
          "watermark").
        * YouTube / Instagram / Threads / Pinterest / others — highest quality
          up to 720p that fits under the 50 MB Telegram limit.
        """
        opts = self._base_opts()
        fmt = _FORMAT_NO_WATERMARK if platform in WATERMARK_PLATFORMS else _FORMAT_UNDER_50MB
        selector = quality_format(quality) if platform == "youtube" else None
        if selector is not None:
            fmt = selector
        opts.update(
            {
                "format": fmt,
                "outtmpl": str(self._out_dir / f"{unique_name}.%(ext)s"),
                "merge_output_format": "mp4",
                "writethumbnail": True, # Video preview uchun rasm yuklanadi
                "postprocessors": [
                    # Remux to mp4 so Telegram can stream it
                    {"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}
                ],
            }
        )
        self._maybe_add_impersonate(opts, platform)
        return opts

    def _audio_opts(self, unique_name: str, platform: str = "") -> dict[str, Any]:
        """
        Fast audio options.

        Downloads the best native audio stream (m4a preferred) without
        any ffmpeg post-processing. Telegram plays m4a and webm natively,
        so we skip MP3 conversion, metadata writing and cover embedding —
        all of which cost 3-5 seconds per download.

        The cover art is DISABLED (writethumbnail=False) so Telegram does
        not show a preview behind the play button.
        """
        opts = self._base_opts()
        opts.update(
            {
                # Prefer a tiny m4a first (64 kbps — ~half the size of 128,
                # still fine for music), then 96 kbps m4a, then any m4a that
                # fits Telegram's 50 MB, then ANY audio that fits (a 1-hour
                # album is ~58 MB as 128 kbps m4a but ~22 MB as YouTube's
                # 50 kbps opus), then anything. Telegram plays m4a natively.
                "format": (
                    "bestaudio[abr<=64][ext=m4a]/"
                    "bestaudio[abr<=96][ext=m4a]/"
                    "bestaudio[ext=m4a][filesize<49M]/"
                    "bestaudio[ext=m4a][filesize_approx<49M]/"
                    "bestaudio[filesize<49M]/"
                    "bestaudio[filesize_approx<49M]/"
                    "worstaudio/"
                    "bestaudio/best"
                ),
                "outtmpl": str(self._out_dir / f"{unique_name}.%(ext)s"),
                "writethumbnail": False,  # Rasm (muqova) yuklanmaydi
                # No postprocessors — download the raw stream as-is.
                "postprocessors": [],
            }
        )
        if platform in AUDIO_EXTRACT_PLATFORMS:
            # These sites ship no audio-only stream, so "best" is a video:
            # pull its sound track out as .m4a (AAC is copied, not
            # re-encoded, so this takes ~1 s) instead of sending a video
            # file as "audio".
            opts["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}
            ]
        self._maybe_add_impersonate(opts, platform)
        return opts

    def _image_opts(self, unique_name: str, platform: str = "") -> dict[str, Any]:
        """
        Options for image galleries (Pinterest photos, TikTok slideshows,
        Instagram carousels).

        `noplaylist` is disabled so yt-dlp downloads every image of a
        multi-image post instead of only the first entry.
        """
        opts = self._base_opts()
        opts.update(
            {
                "noplaylist": False,
                "format": "best",
                "outtmpl": str(self._out_dir / f"{unique_name}.%(ext)s"),
                "writethumbnail": False,
            }
        )
        self._maybe_add_impersonate(opts, platform)
        return opts

    def _collection_opts(self, max_items: int) -> dict[str, Any]:
        """
        Options for probing a *collection* URL (YouTube playlist / channel,
        Instagram Highlights): the flat playlist extractor is enabled so we
        get the entry list cheaply without downloading anything.
        """
        opts = self._base_opts()
        opts.update(
            {
                "noplaylist": False,
                "extract_flat": "in_playlist",
                "playlistend": max_items,
                "skip_download": True,
            }
        )
        return opts

    # ------------------------------------------------------------------ #
    # Blocking helpers (run inside worker threads)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _extract_meta(url: str, opts: dict[str, Any]) -> dict[str, Any]:
        """Fetch metadata without downloading (blocking — use in a thread)."""
        def run(o: dict[str, Any]) -> dict[str, Any]:
            with yt_dlp.YoutubeDL({**o, "skip_download": True}) as ydl:
                return ydl.extract_info(url, download=False)

        return Downloader._retry_without_cookies(url, opts, run)

    @staticmethod
    def _retry_without_cookies(url: str, opts: dict[str, Any], run: Any) -> Any:
        """
        Run `run(opts)`; for Instagram, retry ONCE without cookies on failure.

        Stale or flagged Instagram session cookies make every request fail
        ("Failed to parse JSON", "empty media response") while public posts
        still work anonymously, so an expired cookies.txt must not take the
        whole platform down.
        """
        try:
            return run(opts)
        except Exception as exc:  # noqa: BLE001
            if (
                "cookiefile" not in opts
                or detect_platform(url) != "instagram"
                or is_network_error(str(exc))
            ):
                raise
            logger.warning("Instagram failed with cookies (%s) — retrying without them", str(exc)[:120])
            return run({k: v for k, v in opts.items() if k != "cookiefile"})

    def _extract_meta_cached(
        self, url: str, opts: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Return metadata for `url`, caching the result for 60 s (FIX 6).

        Blocking — call via `asyncio.to_thread`. The cache is bounded so a
        burst of unique links cannot grow memory without limit.
        """
        now = time.monotonic()
        cached = self._meta_cache.get(url)
        if cached is not None and now - cached[0] < self._meta_ttl:
            logger.debug("Metadata cache hit for %s", url)
            return cached[1]
        meta = self._extract_meta(url, opts)
        self._meta_cache[url] = (now, meta)
        if len(self._meta_cache) > 256:
            oldest = min(self._meta_cache, key=lambda k: self._meta_cache[k][0])
            self._meta_cache.pop(oldest, None)
        return meta

    # ------------------------------------------------------------------ #
    # YouTube prefetch
    # ------------------------------------------------------------------ #
    # Extracting a YouTube video (webpage, player JS, API calls, solving the
    # n-challenge with node/deno) takes ~6 s; the download itself ~1-2 s.
    # When a link arrives we start the extraction in the background while the
    # user looks at the preview, so pressing "Video" / "Audio" only downloads.
    _PREFETCH_TTL = 20 * 60   # stream URLs live for hours; keep it modest
    _PREFETCH_MAX = 30        # live YoutubeDL instances kept at most
    _PREFETCH_WAIT = 15.0     # max seconds a download waits for a running prefetch

    @staticmethod
    def _prefetch_key(url: str) -> str:
        """Video id, so youtu.be/X, watch?v=X and X?si=... share one prefetch."""
        return extract_youtube_video_id(url) or url

    def prefetch(self, url: str) -> None:
        """Start extracting `url` in the background (YouTube only, idempotent)."""
        if detect_platform(url) != "youtube":
            return
        key = self._prefetch_key(url)
        if key in self._prefetch_tasks or key in self._prefetched:
            return
        task = asyncio.ensure_future(asyncio.to_thread(self._prefetch_sync, url))
        self._prefetch_tasks[key] = task

        def _done(t: asyncio.Task) -> None:
            self._prefetch_tasks.pop(key, None)
            if not t.cancelled() and t.exception() is not None:
                logger.debug("Prefetch failed for %s: %s", url, t.exception())

        task.add_done_callback(_done)

    def _prefetch_sync(self, url: str) -> None:
        """Blocking: extract with a YoutubeDL that stays open for the download."""
        started = time.monotonic()
        # Extract with the AUDIO format selector: when the extraction itself
        # picks the default video+audio combo (e.g. 399+251), the later
        # download from this instance gets HTTP 403; extracting with an
        # audio selector works for both the audio AND the video download.
        opts = {**self._base_opts(), "format": self._audio_opts("prefetch")["format"]}
        self._maybe_add_impersonate(opts, "youtube")  # YouTube proxy, if any
        ydl = yt_dlp.YoutubeDL(opts)
        try:
            info = ydl.extract_info(url, download=False)
        except Exception:
            ydl.close()
            raise
        self._store_prefetched(url, ydl, info)
        logger.info("Prefetched %s in %.1fs", url, time.monotonic() - started)

    def _store_prefetched(self, url: str, ydl: Any, info: dict[str, Any]) -> None:
        now = time.monotonic()
        self._prefetched[self._prefetch_key(url)] = (now, ydl, info)
        stale = [u for u, (ts, _y, _i) in self._prefetched.items() if now - ts > self._PREFETCH_TTL]
        while len(self._prefetched) - len(stale) > self._PREFETCH_MAX:
            stale.append(min(self._prefetched, key=lambda u: self._prefetched[u][0]))
        for u in dict.fromkeys(stale):
            entry = self._prefetched.pop(u, None)
            if entry is not None:
                try:
                    entry[1].close()
                except Exception:  # noqa: BLE001
                    pass

    async def _take_prefetched(self, url: str) -> Optional[tuple[float, Any, dict[str, Any]]]:
        """The prefetched (ts, ydl, info) for `url` — waits for a running prefetch."""
        key = self._prefetch_key(url)
        task = self._prefetch_tasks.get(key)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=self._PREFETCH_WAIT)
            except Exception:  # noqa: BLE001 - timeout / failed prefetch -> normal path
                return None
        entry = self._prefetched.pop(key, None)  # exclusive use while downloading
        if entry is None or time.monotonic() - entry[0] > self._PREFETCH_TTL:
            if entry is not None:
                entry[1].close()
            return None
        return entry

    @staticmethod
    def _download_prefetched(ydl: Any, info: dict[str, Any], opts: dict[str, Any]) -> dict[str, Any]:
        """
        Blocking: download an already-extracted video with the SAME YoutubeDL,
        re-configured for this request's format / file name / post-processors.
        """
        from yt_dlp.postprocessor import get_postprocessor

        fmt = opts.get("format")
        ydl.params["format"] = fmt
        if callable(fmt):                         # quality_format() selector
            ydl.format_selector = fmt
        else:
            ydl.format_selector = ydl.build_format_selector(fmt) if fmt else None
        ydl.params["outtmpl"] = {"default": opts["outtmpl"]}
        for key in ("merge_output_format", "writethumbnail", "noplaylist"):
            ydl.params[key] = opts.get(key)
        ydl._pps = {when: [] for when in ydl._pps}
        for pp_def in opts.get("postprocessors") or []:
            pp_def = dict(pp_def)
            when = pp_def.pop("when", "post_process")
            ydl.add_post_processor(get_postprocessor(pp_def.pop("key"))(ydl, **pp_def), when=when)
        return ydl.process_ie_result(copy.deepcopy(info), download=True)

    async def _run_with_prefetch(self, url: str, opts: dict[str, Any]) -> dict[str, Any]:
        """Download via the prefetched extraction when possible, else normally."""
        entry = await self._take_prefetched(url)
        if entry is not None:
            ts, ydl, info = entry
            try:
                result = await asyncio.to_thread(self._download_prefetched, ydl, info, opts)
            except Exception as exc:  # noqa: BLE001 - expired URLs etc. -> normal path
                logger.info("Prefetched download failed (%s) — re-extracting %s", exc, url)
                ydl.close()
            else:
                self._store_prefetched_keep_ts(url, ts, ydl, info)  # reusable (Audio <-> Video)
                logger.info("Downloaded %s from prefetch", url)
                return result
        return await asyncio.to_thread(self._run_download_with_fallback, url, opts)

    def _store_prefetched_keep_ts(self, url: str, ts: float, ydl: Any, info: dict[str, Any]) -> None:
        """Put a used entry back without refreshing its age."""
        self._store_prefetched(url, ydl, info)
        self._prefetched[self._prefetch_key(url)] = (ts, ydl, info)

    @staticmethod
    def _run_download(url: str, opts: dict[str, Any]) -> dict[str, Any]:
        """Execute the actual download (blocking — use in a thread)."""
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=True)

    @staticmethod
    def _run_download_with_fallback(url: str, opts: dict[str, Any]) -> dict[str, Any]:
        """
        Like `_run_download`, but if the `impersonate` target is unavailable
        (curl_cffi not installed / unsupported), retry once without it and
        log a one-shot warning. This keeps the bot working on hosts where
        curl_cffi cannot be installed.
        """
        try:
            return Downloader._retry_without_cookies(url, opts, lambda o: Downloader._run_download(url, o))
        except Exception as exc:  # noqa: BLE001
            text = str(exc).lower()
            # A broken cookies.txt (e.g. missing the "# Netscape HTTP Cookie
            # File" header) must not break EVERY download — retry without it.
            if "cookiefile" in opts and (
                "cookies file" in text or "netscape format" in text
            ):
                logger.error(
                    "cookies.txt is unreadable (%s); retrying WITHOUT cookies. "
                    "Fix the file: it must start with '# Netscape HTTP Cookie File'.",
                    exc,
                )
                opts_no_cookies = {k: v for k, v in opts.items() if k != "cookiefile"}
                return Downloader._run_download_with_fallback(url, opts_no_cookies)
            if "impersonate" in text or "curl_cffi" in text:
                logger.warning(
                    "impersonate unavailable (%s); retrying without it. "
                    "Install curl_cffi for TikTok/Snapchat support.",
                    exc,
                )
                opts_no_imp = {k: v for k, v in opts.items() if k != "impersonate"}
                return Downloader._run_download(url, opts_no_imp)
            raise

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    @staticmethod
    async def _to_m4a(source: Path, duration: float) -> Optional[Path]:
        """
        Re-encode an opus/webm audio file to AAC .m4a that fits Telegram.

        64 kbps (fine for music) unless the duration needs less to stay under
        the size limit: a 2-hour album gets ~48 kbps. None on failure (the
        caller then keeps the original file).
        """
        kbps = 64
        if duration > 0:
            budget = settings.max_file_size_bytes * 0.92 * 8 / duration / 1000
            kbps = max(32, min(64, int(budget)))
        dest = source.with_suffix(".m4a")
        started = time.monotonic()
        try:
            code, _out, err = await audio_utils.run_ffmpeg(
                ["ffmpeg", "-y", "-i", str(source), "-vn", "-c:a", "aac",
                 "-b:a", f"{kbps}k", "-movflags", "+faststart", str(dest)],
                timeout=900,
            )
        except Exception as exc:  # noqa: BLE001 - timeout / ffmpeg missing
            logger.warning("m4a conversion failed for %s: %s", source.name, exc)
            dest.unlink(missing_ok=True)
            return None
        if code != 0 or not dest.exists() or dest.stat().st_size == 0:
            logger.warning("m4a conversion failed for %s: %s", source.name, err[-300:])
            dest.unlink(missing_ok=True)
            return None
        logger.info("Converted %s -> m4a %d kbps (%.0f s audio) in %.1fs",
                    source.name, kbps, duration, time.monotonic() - started)
        return dest

    async def detect_kind(self, url: str) -> str:
        """
        Decide whether the URL carries a video, an image gallery or audio.

        Returns: "video" | "image"
        """
        platform = detect_platform(url)

        # TikTok "photo" posts / slideshows carry several images (no video
        # stream). A cheap flat probe tells image posts apart from videos:
        # video entries report a duration, photo-slideshow entries do not.
        if platform == "tiktok":
            if "/photo/" in url:          # yt-dlp: "Unsupported URL"
                return "image"
            try:
                probe_opts = self._collection_opts(1)
                self._maybe_add_impersonate(probe_opts, platform)
                meta = await asyncio.to_thread(
                    self._extract_meta_cached, url, probe_opts
                )
                if self._looks_like_photo_slideshow(meta):
                    return "image"
            except Exception as exc:  # noqa: BLE001 - fall back to video
                logger.debug("tiktok slideshow probe failed: %s", exc)

        # Instagram /p/ URLs are image posts or carousels (never videos).
        # Instagram /reel/, /tv/, /stories/ URLs are always videos.
        is_instagram_image = platform == "instagram" and "/p/" in url

        # Pinterest and Threads frequently carry image posts too.
        if platform in {"pinterest", "threads"} or is_instagram_image:
            try:
                probe_opts = self._base_opts()
                self._maybe_add_impersonate(probe_opts, platform)
                meta = await asyncio.to_thread(
                    self._extract_meta_cached, url, probe_opts
                )

                # Single image: ext tells us directly.
                ext = str(meta.get("ext", "")).lower()
                if ext in {"jpg", "jpeg", "png", "webp", "gif"}:
                    return "image"

                # Carousel / playlist: multiple entries = multiple images.
                if meta.get("_type") == "playlist" and meta.get("entry_count", 1):
                    return "image"

                # No video formats at all → it must be an image post.
                formats = meta.get("formats") or []
                if not formats:
                    return "image"

            except Exception as exc:  # noqa: BLE001 - fall back to video
                logger.debug("%s meta probe failed: %s", platform, exc)
                # For /p/ URLs a probe failure almost always means an image.
                if is_instagram_image or "no video" in str(exc).lower():
                    return "image"

        return "video"

    async def probe(self, url: str, platform: Optional[str] = None) -> dict[str, Any]:
        """
        Metadata only (title, uploader, thumbnail, formats) — no download.

        Shares the 60 s metadata cache with `detect_kind`, so the download
        that usually follows a preview does not hit the site twice.
        """
        platform = platform or detect_platform(url)
        opts = self._base_opts()
        self._maybe_add_impersonate(opts, platform)
        return await asyncio.to_thread(self._extract_meta_cached, url, opts)

    @staticmethod
    def _looks_like_photo_slideshow(meta: dict[str, Any]) -> bool:
        """
        Heuristic used to tell a TikTok "photo" post (slideshow) from a
        regular video or a profile page.

        With a flat playlist probe, video entries report a `duration`,
        while photo-slideshow entries (raw images) do not.
        """
        if meta.get("_type") != "playlist":
            return False
        entries = [e for e in (meta.get("entries") or []) if isinstance(e, dict)]
        if not entries:
            return False
        return all(not e.get("duration") for e in entries[:3])

    async def list_entries(
        self,
        url: str,
        platform: Optional[str] = None,
        max_items: int = 10,
    ) -> tuple[str, list[tuple[str, str]], bool]:
        """
        Probe a *collection* URL (YouTube playlist / channel, Instagram
        Stories Highlights) and return its entries without downloading them.

        Returns:
            (collection_title, [(entry_url, entry_title), ...], is_collection)

            `is_collection` is False when the URL turned out to be a single
            media item — in that case the caller should fall back to the
            regular single-download flow.

        Raises:
            DownloadError: when the collection is unreachable / private.
        """
        platform = platform or detect_platform(url)
        opts = self._collection_opts(max_items)
        self._maybe_add_impersonate(opts, platform)
        try:
            meta = await asyncio.to_thread(
                self._extract_meta_cached, url, opts
            )
        except yt_dlp.utils.DownloadError as exc:
            text = str(exc).lower()
            if "login required" in text or "sign in" in text or "log in" in text:
                raise DownloadError("login_required", str(exc)) from exc
            if (
                "unavailable" in text
                or "private" in text
                or "removed" in text
            ):
                raise DownloadError("video_unavailable", str(exc)) from exc
            if "unsupported url" in text:
                raise DownloadError("unsupported_url", str(exc)) from exc
            raise DownloadError("download_failed", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - any unexpected failure
            logger.exception("Collection probe failed for %s", url)
            raise DownloadError("download_failed", str(exc)) from exc

        title = str(meta.get("title") or "")
        entries = [
            e for e in (meta.get("entries") or []) if isinstance(e, dict)
        ]

        if meta.get("_type") not in ("playlist", "multi_video") or not entries:
            return title, [(url, title)], False

        items: list[tuple[str, str]] = []
        for entry in entries:
            item_url = str(entry.get("url") or entry.get("webpage_url") or "")
            if not item_url.startswith("http"):
                continue
            items.append((item_url, str(entry.get("title") or "")))
            if len(items) >= max_items:
                break

        if not items:
            return title, [(url, title)], False
        return title, items, True

    # ------------------------------------------------------------------ #
    # Snapchat no-watermark helpers
    # ------------------------------------------------------------------ #
    # Keys that may hold the clean (unwatermarked) CDN URL inside the
    # Snapchat web page's embedded JSON.
    _SNAPCHAT_UNWATERMARKED_KEYS = (
        "video_url_unwatermarked",
        "unwatermarkedUrl",
        "unwatermarked_url",
        "cdnUrl",
        "cdn_url",
        "videoUrl",
        "video_url",
    )

    async def _resolve_snapchat_unwatermarked(self, url: str) -> Optional[str]:
        """
        Try to find the unwatermarked CDN URL for a Snapchat spotlight video.

        Fetches the public web page and parses multiple embedded JSON sources
        for keys such as ``video_url_unwatermarked`` / ``unwatermarkedUrl`` /
        ``cdnUrl``, or any ``sc-cdn.net`` URL that is not watermarked.

        Returns the clean URL, or None when it cannot be resolved.
        """
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0 Safari/537.36"
            )
        }
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as resp:
                    if resp.status != 200:
                        logger.debug(
                            "Snapchat page fetch returned %s for %s",
                            resp.status,
                            url,
                        )
                        return None
                    html = await resp.text()
        except Exception as exc:  # noqa: BLE001 - best-effort resolver
            logger.debug("Snapchat page fetch failed for %s: %s", url, exc)
            return None

        # 1) __NEXT_DATA__ script
        for pattern in (
            r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
            r'window\.__INITIAL_STATE__\s*=\s*({.*?})\s*;?\s*</script>',
            r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
        ):
            for match in re.finditer(pattern, html, re.DOTALL):
                try:
                    data = json.loads(match.group(1))
                    found = self._find_unwatermarked_in_obj(data)
                    if found:
                        return found
                except Exception:  # noqa: BLE001 - malformed JSON
                    pass

        # 2) Broad regex fallback: any sc-cdn.net URL without "watermark"
        for m in re.finditer(r"https?://[^\s\"'<>]+", html):
            candidate = m.group(0)
            if (
                "sc-cdn.net" in candidate
                and "watermark" not in candidate.lower()
                and ("video" in candidate.lower() or ".mp4" in candidate.lower())
            ):
                return candidate

        # 3) Try to find video ID and construct unwatermarked URL
        vid_match = re.search(r"spotlight/([A-Za-z0-9_-]+)", url)
        if vid_match:
            vid = vid_match.group(1)
            # Try common unwatermarked CDN patterns
            for pattern in (
                f"https://cf-st.sc-cdn.net/v1/plys/{vid}.mp4",
                f"https://cf-st.sc-cdn.net/v1/plys/{vid}/video.mp4",
                f"https://cf-st.sc-cdn.net/{vid}.mp4",
            ):
                try:
                    timeout = aiohttp.ClientTimeout(total=5)
                    async with aiohttp.ClientSession(timeout=timeout) as session:
                        async with session.head(pattern, headers=headers) as resp:
                            if resp.status == 200:
                                return pattern
                except Exception:  # noqa: BLE001
                    pass

        return None

    def _find_unwatermarked_in_obj(self, obj: Any) -> Optional[str]:
        """Recursively search parsed JSON for an unwatermarked CDN URL."""
        if isinstance(obj, dict):
            # Prefer explicit unwatermarked keys first.
            for key in self._SNAPCHAT_UNWATERMARKED_KEYS:
                value = obj.get(key)
                if isinstance(value, str) and value.startswith("http"):
                    if "watermark" not in value.lower():
                        return value
            for value in obj.values():
                found = self._find_unwatermarked_in_obj(value)
                if found:
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = self._find_unwatermarked_in_obj(value)
                if found:
                    return found
        elif isinstance(obj, str):
            if (
                "cf-st.sc-cdn.net" in obj
                and "watermark" not in obj.lower()
                and obj.startswith("http")
            ):
                return obj
        return None

    async def _download_direct(
        self, url: str, platform: str, name: str, kind: str = "video"
    ) -> DownloadResult:
        """
        Download a direct media URL (e.g. the unwatermarked Snapchat CDN link)
        with yt-dlp and build a DownloadResult.
        """
        opts = self._base_opts()
        opts.update(
            {
                "noplaylist": True,
                "format": "best",
                "outtmpl": str(self._out_dir / f"{name}.%(ext)s"),
                "writethumbnail": False,
                "postprocessors": [
                    {"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}
                ],
            }
        )
        self._maybe_add_impersonate(opts, platform)
        async with self._semaphore:
            info = await asyncio.to_thread(
                self._run_download_with_fallback, url, opts
            )
        return await self._build_result(info, platform, kind, name)

    async def download(
        self,
        url: str,
        platform: Optional[str] = None,
        as_audio: bool = False,
        unique_name: Optional[str] = None,
        friendly_name: Optional[str] = None,
        quality: Optional[str] = None,
    ) -> DownloadResult:
        """
        Download media from a URL.

        Args:
            url: media link.
            platform: pre-detected platform (auto-detected when omitted).
            as_audio: when True the best native audio stream is downloaded
                (m4a / webm, no conversion).
            unique_name: file name without extension (auto when omitted).
            friendly_name: human-readable file name (e.g. the video title).
                Sanitized and used as the output file name so Telegram shows
                the clean title instead of the hashed name.

        Returns:
            DownloadResult with the local file path and metadata.

        Raises:
            DownloadError: when the link is invalid or the download fails.
        """
        platform = platform or detect_platform(url)

        # FIX 1: unique suffix so two concurrent downloads of the same URL
        # never collide on the same output filename (data corruption).
        suffix = _unique_suffix()

        # Snapchat: try to fetch the unwatermarked CDN version first. When the
        # clean URL cannot be resolved we fall back to the normal (watermarked)
        # download and flag the result so the handler can notify the user.
        if (
            platform == "snapchat"
            and not as_audio
            and settings.snapchat_no_watermark
        ):
            unwatermarked = await self._resolve_snapchat_unwatermarked(url)
            base = unique_name or f"{platform}_{abs(hash(url)) % 10**10}"
            if friendly_name:
                base = _safe_filename(friendly_name, base)
            name = f"{base}_{suffix}"
            if unwatermarked:
                logger.info("Snapchat: using unwatermarked URL for %s", url)
                return await self._download_direct(
                    unwatermarked, platform, name, kind="video"
                )
            logger.info(
                "Snapchat: unwatermarked URL not found, using watermarked for %s",
                url,
            )

        kind = "audio" if as_audio else await self.detect_kind(url)
        base = unique_name or f"{platform}_{abs(hash(url)) % 10**10}"
        if friendly_name:
            base = _safe_filename(friendly_name, base)
        # FIX 1: always append a unique suffix to prevent filename collisions.
        name = f"{base}_{suffix}"

        # Task queue: wait for a free slot
        async with self._semaphore:
            # Photo posts: yt-dlp only knows videos, gallery-dl reads images.
            if kind == "image" and platform in gallery.GALLERY_PLATFORMS:
                try:
                    return await self._gallery_download(url, platform, name)
                except DownloadError as exc:
                    logger.info("gallery-dl failed for %s (%s), trying yt-dlp", url, exc.key)
            try:
                if kind == "audio":
                    opts = self._audio_opts(name, platform)
                elif kind == "image":
                    opts = self._image_opts(name, platform)
                else:
                    opts = self._video_opts(name, platform, quality)

                logger.info("Downloading %s (%s) as %s%s", url, platform, kind,
                            f" [{quality}]" if quality and kind == "video" else "")
                if platform == "youtube":
                    # Reuses the background extraction started by `prefetch`.
                    info = await self._run_with_prefetch(url, opts)
                else:
                    info = await asyncio.to_thread(
                        self._run_download_with_fallback, url, opts
                    )
            except yt_dlp.utils.DownloadError as exc:
                logger.warning("yt-dlp error for %s: %s", url, exc)
                text = str(exc).lower()
                if platform == "youtube":
                    health.note_youtube_error(text)   # cookies expired? -> admin
                if is_network_error(text):
                    # The site itself is unreachable (blocked / down) — not
                    # a bad link. Callers may fall back (TikTok -> tikwm).
                    raise DownloadError("site_unreachable", str(exc)) from exc
                if (
                    "login required" in text
                    or "you need to log in" in text
                    or "sign in" in text
                    or "login" in text
                ):
                    raise DownloadError("login_required", str(exc)) from exc
                if "unsupported url scheme" in text:
                    raise DownloadError("invalid_link", str(exc)) from exc
                if "unsupported url" in text:
                    # A short link (vm.tiktok.com) that resolved to a photo post.
                    if not as_audio and kind == "video" and platform in gallery.GALLERY_PLATFORMS:
                        logger.info("yt-dlp cannot read %s → trying its photos", url)
                        return await self._gallery_download(url, platform, name)
                    raise DownloadError("unsupported_url", str(exc)) from exc
                if (
                    "unavailable" in text
                    or "not available" in text
                    or "private" in text
                    or "removed" in text
                    or "no longer available" in text
                ):
                    raise DownloadError("video_unavailable", str(exc)) from exc
                if (
                    "no video found" in text
                    or "no video formats found" in text
                    or "there is no video" in text
                    or "no video could be found" in text
                ):
                    # The link is a photo post / slideshow, not a video.
                    if not as_audio and kind == "video" and platform in gallery.GALLERY_PLATFORMS:
                        logger.info("No video in %s → downloading its photos", url)
                        return await self._gallery_download(url, platform, name)
                    raise DownloadError(
                        "invalid_link" if "no video found" in text else "image_failed",
                        str(exc),
                    ) from exc
                raise DownloadError("download_failed", str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - any unexpected failure
                logger.exception("Unexpected download error for %s", url)
                # NoSupportingHandlers ("Unsupported url scheme: ...") is NOT
                # a DownloadError subclass, so it lands here. Map it friendly.
                if "unsupported url scheme" in str(exc).lower():
                    raise DownloadError("invalid_link", str(exc)) from exc
                raise DownloadError("download_failed", str(exc)) from exc

        result = await self._build_result(info, platform, kind, name)
        # Snapchat fallback: the normal download carries a watermark.
        if platform == "snapchat" and not as_audio:
            result.watermarked = True
        return result

    async def _gallery_download(self, url: str, platform: str, name: str) -> DownloadResult:
        """Photos of a post through gallery-dl (see services/gallery.py)."""
        try:
            files = await gallery.download_images(url, self._out_dir, name)
        except gallery.GalleryError as exc:
            raise DownloadError(exc.key, exc.detail) from exc
        return DownloadResult(
            file_path=files[0],
            platform=platform,
            content_type="image",
            filesize=sum(f.stat().st_size for f in files),
            webpage_url=url,
            extra_files=files[1:],
        )

    async def _build_result(
        self, info: dict[str, Any] | None, platform: str, kind: str, name: str
    ) -> DownloadResult:
        """Locate the produced file(s) and build the DownloadResult."""
        if not info:
            raise DownloadError("download_failed", "no metadata returned")
        # yt-dlp may return a playlist wrapper for galleries
        entries = info.get("entries")
        files: list[Path] = []
        if entries:
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                # FIX 3: guard against an empty `requested_downloads` list.
                # `dict.get(key, default)` only returns the default when the
                # key is absent — an empty list `[]` used to raise IndexError.
                reqs = entry.get("requested_downloads") or []
                if isinstance(reqs, list) and reqs:
                    fp = reqs[0].get("filepath") if isinstance(reqs[0], dict) else None
                    if fp:
                        files.extend(self._find_files(str(fp)))
                fp = entry.get("filepath")
                if fp:
                    files.extend(self._find_files(fp))
        if not files:
            requested = info.get("requested_downloads") or []
            for item in requested:
                if isinstance(item, dict):
                    fp = item.get("filepath")
                    if fp:
                        files.extend(self._find_files(fp))
        if not files:
            fp = info.get("filepath") or info.get("_filename")
            if fp:
                files.extend(self._find_files(fp))
        if not files:
            files = self._find_files(str(self._out_dir / name))

        # F9: for multi-entry galleries yt-dlp reports the same file under
        # both `requested_downloads[0].filepath` and `entry.filepath`, so the
        # same image can appear twice. Deduplicate while keeping order.
        files = list(dict.fromkeys(files))

        if not files:
            raise DownloadError("download_failed", "output file not found")

        # For audio, prefer the native container (m4a / webm) — no conversion.
        # The thumbnail may also exist and is kept in extra_files.
        if kind == "audio":
            preferred_exts = (".m4a", ".webm", ".opus", ".ogg", ".mp3")
            audio_only = [f for f in files if f.suffix.lower() in preferred_exts]
            if audio_only:
                files = audio_only
            else:
                # FIX 11: no preferred audio ext matched (e.g. .aac / .flac).
                # Keep only audio files so we never send the cover thumbnail
                # as a generic `document` alongside the audio.
                audio_like = [
                    f for f in files
                    if f.suffix.lower()
                    not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}
                ]
                if audio_like:
                    files = audio_like
            # Telegram's audio player takes MP3 / M4A; a .webm / .opus file
            # (what fits 50 MB for a long album) would arrive as a plain
            # document. Re-encode it to AAC sized to fit the limit.
            if files[0].suffix.lower() in {".webm", ".opus", ".ogg"}:
                converted = await self._to_m4a(files[0], float(info.get("duration") or 0.0))
                if converted is not None:
                    await audio_utils.remove_file(files[0])
                    files[0] = converted

        main = files[0]
        # Verify size limit (Telegram rejects bigger files)
        total_size = sum(f.stat().st_size for f in files)
        if total_size > settings.max_file_size_bytes and kind != "image":
            # Delete the oversized file and raise an error instead of splitting
            for f in files:
                await audio_utils.remove_file(f)
            raise DownloadError(
                "file_too_large",
                f"File size {total_size} exceeds limit "
                f"{settings.max_file_size_bytes}",
            )

        content_type = {"audio": "audio", "image": "image"}.get(kind, "video")
        duration = float(info.get("duration") or 0.0)
        if content_type == "audio" and duration <= 0.0 and platform != "youtube":
            # yt-dlp sometimes omits duration for native audio streams —
            # probe the produced file with ffprobe as a fallback. YouTube
            # always reports duration, so the slow probe is skipped there.
            try:
                duration = float(await audio_utils.get_duration(main))
            except Exception:  # noqa: BLE001 - duration is best-effort
                duration = 0.0

        # For audio, expose the original title / performer so the handler
        # can pass them to Telegram.
        title = str(info.get("title") or "")
        performer = str(
            info.get("artist")
            or info.get("uploader")
            or info.get("channel")
            or info.get("creator")
            or ""
        )

        return DownloadResult(
            file_path=main,
            platform=platform,
            content_type=content_type,
            title=title,
            duration=duration,
            filesize=main.stat().st_size,
            webpage_url=str(info.get("webpage_url") or ""),
            performer=performer,
            extra_files=[f for f in files if f != main],
            height=int(info.get("height") or 0) if content_type == "video" else 0,
        )

    @staticmethod
    def _find_files(prefix: str) -> list[Path]:
        """Return existing files matching the given path/prefix."""
        if not prefix:
            return []
        path = Path(prefix)
        if path.exists():
            return [path]
        base = Path(str(prefix))
        parent = base.parent if base.parent.exists() else settings.download_path
        matches = sorted(parent.glob(base.name + "*"))
        return [m for m in matches if m.is_file()]

    @staticmethod
    async def cleanup(paths: list[Path]) -> None:
        """Delete temporary files after they were sent to the user."""
        for path in paths:
            await audio_utils.remove_file(path)