"""
services/cleanup.py — automatic cleanup of old downloaded files.

Two strategies run in parallel:
  1. Time-based:   delete files older than MAX_AGE_HOURS (default: 5 hours).
  2. Count-based:  keep at most MAX_FILES files (default: 20), delete oldest.

The cleanup task runs in the background and never blocks the bot.
Added FileLease protection to prevent deleting files during Telegram uploads.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

from config import settings

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ #
# Tunables — change these if you want different behaviour
# ------------------------------------------------------------------ #
MAX_AGE_HOURS = 5        # Delete files older than this (hours)
MAX_FILES = 20           # Keep at most this many files in the folder
CHECK_INTERVAL = 60 * 60 # Run cleanup every hour (seconds)

# ------------------------------------------------------------------ #
# Himoya mexanizmi (FileLease)
# ------------------------------------------------------------------ #
_active_files: set[str] = set()

def _normalize_path(p: Path | str) -> str:
    """Windows/Linux uchun yo'llarni bir xil formatga keltirish (case-sensitive muammosini hal qiladi)."""
    return os.path.normcase(os.path.abspath(str(p))).lower()

class FileLease:
    """Faylni yuklash vaqtida o'chirilishdan himoya qiluvchi klass."""
    def __init__(self, file_paths):
        self.file_paths = {_normalize_path(p) for p in file_paths}
        
    def __enter__(self):
        _active_files.update(self.file_paths)
        return self
        
    def __exit__(self, exc_type, exc_val, exc_tb):
        _active_files.difference_update(self.file_paths)


def _cleanup_once(directory: Path) -> tuple[int, int]:
    """
    Perform a single cleanup pass. Returns (deleted_by_age, deleted_by_count).
    Blocking — call via asyncio.to_thread().
    """
    if not directory.exists():
        return 0, 0

    # Collect all files with their modification times
    files: list[tuple[Path, float]] = []
    for entry in directory.iterdir():
        if not entry.is_file():
            continue
        # Skip cache subfolder
        if entry.name == "cache":
            continue
        
        # Agar fayl hozir Telegramga yuborilayotgan bo'lsa, ro'yxatga qo'shmaymiz
        abs_path = _normalize_path(entry)
        if abs_path in _active_files:
            continue

        try:
            files.append((entry, entry.stat().st_mtime))
        except OSError:
            continue

    now = time.time()
    deleted_age = 0
    deleted_count = 0

    # ---------- Strategy 1: delete by age --------------------------- #
    max_age_seconds = MAX_AGE_HOURS * 3600
    remaining: list[tuple[Path, float]] = []
    for path, mtime in files:
        if now - mtime > max_age_seconds:
            try:
                path.unlink()
                deleted_age += 1
                logger.info("Cleanup: deleted (age) %s", path.name)
            except OSError as exc:
                logger.warning("Cleanup: cannot delete %s: %s", path.name, exc)
        else:
            remaining.append((path, mtime))

    # ---------- Strategy 2: delete by count ------------------------- #
    if len(remaining) > MAX_FILES:
        # Sort by modification time (oldest first)
        remaining.sort(key=lambda x: x[1])
        to_delete = remaining[: len(remaining) - MAX_FILES]
        for path, _ in to_delete:
            try:
                path.unlink()
                deleted_count += 1
                logger.info("Cleanup: deleted (count) %s", path.name)
            except OSError as exc:
                logger.warning("Cleanup: cannot delete %s: %s", path.name, exc)

    return deleted_age, deleted_count


async def cleanup_worker(directory: Path | None = None) -> None:
    """Background task: periodically clean up old / excess files."""
    directory = directory or settings.download_path
    logger.info(
        "Cleanup worker started (dir=%s, max_age=%dh, max_files=%d)",
        directory, MAX_AGE_HOURS, MAX_FILES,
    )

    while True:
        try:
            deleted_age, deleted_count = await asyncio.to_thread(
                _cleanup_once, directory
            )
            if deleted_age or deleted_count:
                logger.info(
                    "Cleanup done: %d by age, %d by count",
                    deleted_age, deleted_count,
                )
        except Exception:  # noqa: BLE001 — never crash the bot
            logger.exception("Cleanup worker error")

        await asyncio.sleep(CHECK_INTERVAL)


async def run_cleanup_now(directory: Path | None = None) -> tuple[int, int]:
    """Run a single cleanup pass immediately (used for testing)."""
    directory = directory or settings.download_path
    return await asyncio.to_thread(_cleanup_once, directory)


__all__ = ["cleanup_worker", "run_cleanup_now", "MAX_AGE_HOURS", "MAX_FILES", "FileLease"]