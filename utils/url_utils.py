"""
utils/url_utils.py — small URL helpers shared across handlers.

Currently only the YouTube video-ID extractor, which used to live inside
handlers/download.py. Pulled out so other modules (e.g. the fast audio
stream path in handlers/search.py) can reuse it without importing a private
symbol from another handler.
"""

from __future__ import annotations

import re
from typing import Optional

__all__ = ["extract_youtube_video_id"]

_VIDEO_ID_PATTERNS = (
    r"youtu\.be/([A-Za-z0-9_-]{11})",
    r"[?&]v=([A-Za-z0-9_-]{11})",
    r"youtube\.com/shorts/([A-Za-z0-9_-]{11})",
    r"youtube\.com/embed/([A-Za-z0-9_-]{11})",
    r"youtube\.com/live/([A-Za-z0-9_-]{11})",
)


def extract_youtube_video_id(url: str) -> Optional[str]:
    """
    Extract the 11-character YouTube video ID from any common URL form:
    youtu.be/ID, youtube.com/watch?v=ID, youtube.com/shorts/ID,
    youtube.com/embed/ID, youtube.com/live/ID
    """
    if not url:
        return None
    for pattern in _VIDEO_ID_PATTERNS:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


# --------------------------------------------------------------------------- #
# Self-check (run: python -m utils.url_utils)
# --------------------------------------------------------------------------- #
if __name__ == "__main__":  # pragma: no cover - manual smoke test
    cases = {
        "https://youtu.be/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s": "dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://example.com/not-a-video": None,
        "": None,
    }
    for url, expected in cases.items():
        got = extract_youtube_video_id(url)
        assert got == expected, f"{url!r} -> {got!r} (expected {expected!r})"
    print("url_utils self-check OK")
