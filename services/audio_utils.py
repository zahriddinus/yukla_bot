"""
services/audio_utils.py — ffmpeg helpers.

All functions run ffmpeg asynchronously through a thread pool,
because ffmpeg is a blocking subprocess.

Required: the `ffmpeg` binary must be resolvable — either found in PATH
(install it with your OS package manager) or pointed to explicitly through
`FFMPEG_LOCATION` (a folder containing the binaries, or a full path).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from config import settings

logger = logging.getLogger(__name__)


def _candidate(name: str) -> Optional[str]:
    """Build the FFMPEG_LOCATION candidate path for `name`, or None if unset."""
    location = settings.ffmpeg_location
    if not location:
        return None
    path = Path(location)
    if path.is_dir():
        return str(path / (f"{name}.exe" if os.name == "nt" else name))
    if path.stem.lower() == name:
        return str(path)
    return str(path.parent / (f"{name}.exe" if os.name == "nt" else name))


def _resolve_exe(name: str) -> str:
    """
    Resolve an ffmpeg-family binary (ffmpeg / ffprobe).

    Prefers `settings.ffmpeg_location` (either a folder containing the
    binaries or a full path to one of them; sibling binaries are looked up in
    the same folder). A configured location that does not actually exist is
    ignored, so a stale path (e.g. a Windows path left in `.env` on a Linux
    server) falls back to PATH instead of breaking the bot.
    """
    candidate = _candidate(name)
    if candidate and Path(candidate).exists():
        return candidate
    return name


def _exe_available(name: str) -> bool:
    """Return True when `name` can be found via FFMPEG_LOCATION or PATH."""
    return shutil.which(_resolve_exe(name)) is not None


def ffmpeg_available() -> bool:
    """Return True when the ffmpeg binary is resolvable (PATH or FFMPEG_LOCATION)."""
    return _exe_available("ffmpeg")


async def run_ffmpeg(args: list[str], timeout: int = 300) -> tuple[int, str, str]:
    """
    Run an ffmpeg command asynchronously.

    Args:
        args: arguments passed to ffmpeg (args[0] must be "ffmpeg").
        timeout: max seconds to wait for completion.

    Returns:
        (return_code, stdout, stderr)
    """
    if not ffmpeg_available():
        raise RuntimeError(
            "ffmpeg is not installed. Install ffmpeg or set FFMPEG_LOCATION."
        )
    if args and args[0] == "ffmpeg":
        args = [_resolve_exe("ffmpeg"), *args[1:]]
    logger.debug("ffmpeg %s", " ".join(args))
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise RuntimeError("ffmpeg timed out")
    return process.returncode or 0, stdout.decode(errors="ignore"), stderr.decode(
        errors="ignore"
    )


async def extract_audio(source: Path, dest: Optional[Path] = None) -> Path:
    """
    Extract the audio stream of a media file into an MP3 file.

    Args:
        source: input video/audio file.
        dest: output path (defaults to <source>.mp3).

    Returns:
        Path to the produced MP3 file.
    """
    dest = dest or source.with_suffix(".mp3")
    code, _, err = await run_ffmpeg(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(source),
            "-vn",
            "-acodec",
            "libmp3lame",
            "-q:a",
            "2",
            str(dest),
        ]
    )
    if code != 0 or not dest.exists():
        raise RuntimeError(f"ffmpeg audio extraction failed: {err[-400:]}")
    return dest


async def get_duration(source: Path) -> float:
    """
    Return media duration in seconds using ffprobe (bundled with ffmpeg).

    Falls back to 0.0 when ffprobe is unavailable.
    """
    if not _exe_available("ffprobe"):
        return 0.0
    ffprobe = _resolve_exe("ffprobe")
    process = await asyncio.create_subprocess_exec(
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(source),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate()
    try:
        return float(stdout.decode().strip())
    except ValueError:
        return 0.0


async def remove_file(path: Optional[Path]) -> None:
    """Delete a file if it exists, ignoring errors (cleanup helper)."""
    if path is None:
        return
    try:
        await asyncio.to_thread(path.unlink, True)
    except OSError as exc:  # pragma: no cover - best effort cleanup
        logger.debug("Could not remove %s: %s", path, exc)
