"""
services/search_rank.py — clean up and order YouTube search results.

YouTube's relevance order mixes the artist's songs with karaoke tracks,
unrelated "lyrics" uploads and hour-long compilations. `rank_results`:

  * drops results that mention none of the query's words (title + channel),
    unless that would throw away most of the list (transliteration, typos);
  * boosts official uploads (VEVO, "- Topic", "Official", the artist's own
    channel); sinks karaoke / instrumental / "minus" versions to the bottom
    and demotes lyric videos, remixes, sped-up / slowed edits. Nothing is
    dropped for its title alone: Uzbek uploads often tag the real song
    "lyrics, qo'shiq matni, karaoke";
  * keeps albums and compilations (people download them once and listen on
    the go) but marks them `is_album` and lists them after the songs —
    first when the query itself asks for an album / mix / collection.

Pure functions, no I/O: easy to test, safe to call from any handler.
"""

from __future__ import annotations

import re
from typing import Any

ALBUM_SECONDS = 10 * 60         # longer than this = album / compilation / mix
MAX_SECONDS = 2 * 60 * 60       # longer: 10-hour loops, streams -> dropped
_KEEP_RATIO = 0.4               # never let the word filter drop more than 60 %

_CYR = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "j", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "x", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "",
    "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya", "ў": "o", "қ": "q",
    "ғ": "g", "ҳ": "h",
})
_APOSTROPHES = re.compile(r"[ʻʼ’‘`´'ʹ]")
_NON_WORD = re.compile(r"[^0-9a-z]+")

# Versions that are not the artist singing: sunk to the bottom unless asked.
_EXCLUDE = ("karaoke", "караоке", "instrumental", "минус", "minus", "backing track")
# No vocals at all (worse than "karaoke", which Uzbek uploads often misuse).
_NO_VOCALS = ("instrumental", "минус", "minus", "backing track")
# Lower in the list (still shown): fan edits and lyric uploads.
_DEMOTE = (
    "lyrics", "lyric", "qoshiq matni", "текст", "matni", "remix", "slowed",
    "sped up", "speed up", "8d", "bass boosted", "nightcore", "reverb",
    "cover", "кавер", "tiktok", "status", "short",
)
_OFFICIAL_TITLE = ("official", "премьера", "premyera", "rasmiy", "клип", "klip")
_OFFICIAL_CHANNEL = ("vevo", "- topic", "official", "music", "records", "tv")
_ALBUM_WORDS = (
    "albom", "album", "альбом", "toplam", "to'plam", "сборник", "mix", "микс",
    "playlist", "barcha qoshiqlari", "all songs", "best songs", "top hits",
)


def normalize(text: str) -> str:
    """Lowercase, Cyrillic -> Latin, apostrophes removed, punctuation -> spaces."""
    text = _APOSTROPHES.sub("", (text or "").lower()).translate(_CYR)
    return _NON_WORD.sub(" ", text).strip()


def _tokens(text: str) -> list[str]:
    return [t for t in normalize(text).split() if len(t) >= 3]


def _has_any(haystack: str, needles: tuple[str, ...]) -> bool:
    return any(n in haystack for n in needles)


def _match_count(query_tokens: list[str], text: str) -> int:
    """How many query words (or their first 5 letters: typos, suffixes) occur."""
    words = text.split()
    return sum(
        1 for q in query_tokens
        if any(w.startswith(q[:5]) or q in w for w in words)
    )


def _matches(query_tokens: list[str], text: str) -> bool:
    return _match_count(query_tokens, text) > 0


def rank_results(query: str, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a cleaned, re-ordered copy of `results` (see module docstring)."""
    q_norm = normalize(query)
    q_tokens = _tokens(query)
    wants_album = _has_any(q_norm, tuple(normalize(w) for w in _ALBUM_WORDS))
    wants_excluded = _has_any(q_norm, _EXCLUDE)
    wants_demoted = _has_any(q_norm, _DEMOTE)

    items: list[dict[str, Any]] = []
    for item in results:
        duration = int(item.get("duration") or 0)
        if duration > MAX_SECONDS:
            continue
        title = normalize(item.get("title", ""))
        channel = normalize(item.get("uploader", ""))
        items.append({**item, "_title": title, "_channel": channel,
                      "is_album": duration > ALBUM_SECONDS})

    # Unrelated results: none of the query words in title or channel.
    if q_tokens:
        related = [i for i in items if _matches(q_tokens, f"{i['_title']} {i['_channel']}")]
        if len(related) >= max(1, int(len(items) * _KEEP_RATIO)):
            items = related

    def score(pair: tuple[int, dict[str, Any]]) -> tuple[int, float]:
        """(query words matched, quality): matching the query always wins."""
        position, item = pair
        matched = _match_count(q_tokens, f"{item['_title']} {item['_channel']}")
        value = -float(position)                      # keep YouTube's order as the base
        title, channel = item["_title"], item["_channel"]
        if _has_any(title, _OFFICIAL_TITLE):
            value += 4
        if _has_any(channel, _OFFICIAL_CHANNEL):
            value += 3
        if q_tokens and _matches(q_tokens, channel):  # the artist's own channel
            value += 5
        if not wants_demoted and _has_any(title, _DEMOTE):
            value -= 8
        if not wants_excluded and _has_any(title, _EXCLUDE):
            value -= 10
            if _has_any(title, _NO_VOCALS):
                value -= 25
        return matched, value

    ordered = [item for _pos, item in sorted(enumerate(items), key=score, reverse=True)]
    songs = [i for i in ordered if not i["is_album"]]
    albums = [i for i in ordered if i["is_album"]]
    ordered = albums + songs if wants_album else songs + albums
    for item in ordered:
        item.pop("_title", None)
        item.pop("_channel", None)
    return ordered


__all__ = ["rank_results", "normalize", "ALBUM_SECONDS", "MAX_SECONDS"]
