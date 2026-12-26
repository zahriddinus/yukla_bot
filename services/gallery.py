"""
Photo posts through gallery-dl.

yt-dlp only knows videos: Pinterest image pins, Instagram photo posts /
carousels and TikTok photo posts all fail there with "No video formats".
gallery-dl reads the same posts and returns the original images.

It runs as a separate process (python -m gallery_dl): a hard timeout, no
shared state with the bot, and its memory is freed when it exits.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from config import settings
from services import audio_utils

logger = logging.getLogger(__name__)

# Platforms whose photo posts gallery-dl can read (the bot's own list).
GALLERY_PLATFORMS: frozenset[str] = frozenset(
    {"instagram", "pinterest", "tiktok", "snapchat"}
)

MAX_IMAGES = 10                       # one Telegram album
IMAGE_EXTS = ("jpg", "jpeg", "png", "webp")
_TIMEOUT = 90                         # seconds for the whole post
# Telegram photos: <= 10 MB and width + height <= 10000. It shows them at
# 2560 px at most anyway, so bigger or exotic files are re-encoded to jpg.
_PHOTO_MAX_BYTES = 9 * 1024 * 1024
_PHOTO_MAX_SIDE = 2560


class GalleryError(Exception):
    """`key` is a locale key (same keys as downloader.DownloadError)."""

    def __init__(self, key: str, detail: str = "") -> None:
        super().__init__(detail or key)
        self.key = key
        self.detail = detail


def available() -> bool:
    try:
        import gallery_dl  # noqa: F401
    except ImportError:
        return False
    return True


def _error_key(text: str) -> str:
    t = text.lower()
    if "401" in t or "login" in t or "authoriz" in t or "redirect to login" in t:
        return "login_required"
    if "notfound" in t or "404" in t or "not found" in t or "private" in t:
        return "video_unavailable"
    if "unsupported url" in t or "no suitable extractor" in t:
        return "unsupported_url"
    return "image_failed"


def _command(url: str, out_dir: Path, name: str) -> list[str]:
    literal = name.replace("{", "{{").replace("}", "}}")
    cmd = [
        sys.executable, "-m", "gallery_dl",
        "--quiet",
        "--directory", str(out_dir),
        "--filename", literal + "_g{num:>02}.{extension}",
        "--range", f"1-{MAX_IMAGES}",
        "--filter", f"extension in {IMAGE_EXTS!r}",
        "--http-timeout", "20",
        "--retries", "2",
        "--no-part",
        "--no-mtime",
        "--config-ignore",
    ]
    cookies = settings.cookies_path
    if cookies:
        cmd += ["--cookies", str(cookies)]
    cmd.append(url)
    return cmd


async def _fit_for_telegram(path: Path) -> Path:
    """Re-encode to a <= 2560 px jpg when Telegram might refuse the photo."""
    ext = path.suffix.lower().lstrip(".")
    if ext in ("jpg", "jpeg", "png") and path.stat().st_size <= _PHOTO_MAX_BYTES:
        return path
    dest = path.with_name(path.stem + "_tg.jpg")
    side = _PHOTO_MAX_SIDE
    scale = (f"scale='if(gt(iw,ih),min({side},iw),-2)'"
             f":'if(gt(iw,ih),-2,min({side},ih))'")
    try:
        code, _out, err = await audio_utils.run_ffmpeg(
            ["ffmpeg", "-y", "-i", str(path), "-vf", scale, "-frames:v", "1",
             "-q:v", "3", str(dest)],
            timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 - keep the original file
        logger.warning("photo re-encode failed for %s: %s", path.name, exc)
        return path
    if code != 0 or not dest.exists() or dest.stat().st_size == 0:
        logger.warning("photo re-encode failed for %s: %s", path.name, err[-200:])
        dest.unlink(missing_ok=True)
        return path
    path.unlink(missing_ok=True)
    return dest


def _outputs(out_dir: Path, name: str) -> list[Path]:
    return sorted(p for p in out_dir.glob(f"{name}_g*") if p.is_file())


async def download_images(url: str, out_dir: Path, name: str) -> list[Path]:
    """
    Download up to MAX_IMAGES photos of one post as out_dir/<name>_gNN.<ext>.

    Returns the image paths in post order. Raises GalleryError.
    """
    if not available():
        raise GalleryError("image_failed", "gallery-dl is not installed")
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        *_command(url, out_dir, name),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _out, err_b = await asyncio.wait_for(proc.communicate(), timeout=_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        for p in _outputs(out_dir, name):
            p.unlink(missing_ok=True)
        raise GalleryError("image_failed", "gallery-dl timed out") from None
    err = err_b.decode("utf-8", "replace").strip()

    produced = _outputs(out_dir, name)
    files = [p for p in produced
             if p.suffix.lower().lstrip(".") in IMAGE_EXTS and p.stat().st_size > 0]
    for p in produced:
        if p not in files:
            p.unlink(missing_ok=True)
    if not files:
        logger.info("gallery-dl: no images for %s (rc=%s): %s",
                    url, proc.returncode, err[-300:])
        raise GalleryError(_error_key(err) if err else "image_failed", err[-500:])

    fitted = [await _fit_for_telegram(p) for p in files[:MAX_IMAGES]]
    logger.info("gallery-dl: %d image(s) for %s", len(fitted), url)
    return fitted
