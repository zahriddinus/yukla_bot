"""
utils/text.py — cleaning YouTube-style song titles.

"🎵 Dua Lipa – Training Season  (Lyrics)"  ->  ("Dua Lipa", "Training Season")
"Video, Shahzoda - Ayt (Official Video) | 2024"  ->  ("Shahzoda", "Ayt")
"""

from __future__ import annotations

import re

# (...) / [...] / 【...】 parts: "(Lyrics)", "[Official Video]", "(feat. X)" ...
_BRACKETS = re.compile(r"\s*[\(\[【][^\)\]】]*[\)\]】]")
# Everything after a "|" or "//" is usually channel spam.
_TAIL = re.compile(r"\s*(\||//).*$")
# Emoji / pictographs / symbols at the edges or between words.
_SYMBOLS = re.compile(
    "[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍#*]+"
)
_LEADING_JUNK = re.compile(r"^(video|audio|music|klip|clip)\s*[,:\-–—]\s*", re.I)
_FEAT = re.compile(r"\s+(feat\.?|ft\.?|featuring)\s+.*$", re.I)
_DASHES = (" - ", " – ", " — ", " -- ")
_CHANNEL_SUFFIXES = re.compile(r"\s*(-\s*topic|vevo|official|music)\s*$", re.I)


def _squash(text: str) -> str:
    return re.sub(r"\s{2,}", " ", text).strip(" -–—_.,")


def clean_title(raw: str) -> str:
    """Strip emoji, bracketed notes and channel spam from a title."""
    text = _SYMBOLS.sub(" ", raw or "")
    text = _TAIL.sub("", text)
    text = _BRACKETS.sub("", text)
    text = _LEADING_JUNK.sub("", _squash(text))
    return _squash(text)


def split_artist_title(raw_title: str, performer: str = "") -> tuple[str, str]:
    """
    Best-effort (artist, title) from a video title and its uploader.

    "Artist - Title" titles are split on the dash; otherwise the uploader
    (minus "- Topic" / "VEVO" suffixes) is used as the artist.
    """
    text = clean_title(raw_title)
    for dash in _DASHES:
        if dash in text:
            artist, title = text.split(dash, 1)
            return _squash(artist), _squash(_FEAT.sub("", title))
    artist = _squash(_CHANNEL_SUFFIXES.sub("", clean_title(performer)))
    return artist, _squash(_FEAT.sub("", text))


def display_name(raw_title: str, performer: str = "") -> str:
    """'Artist — Title' (or just the title) for lists and quiz answers."""
    artist, title = split_artist_title(raw_title, performer)
    if artist and title and artist.lower() not in title.lower():
        return f"{artist} — {title}"
    return title or artist


__all__ = ["clean_title", "split_artist_title", "display_name"]
