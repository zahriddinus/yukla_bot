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
  * gives every artist a turn: within the same match level the best version
    of each artist comes first and the artist's other uploads follow, so a
    song title shared by several singers shows all of them on page one;
  * adds `artist_hint` (the channel name) when the title does not say who
    sings, so the list can show "Onajon · Shohruhxon";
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
SHORT_SECONDS = 60              # shorter: Shorts / fan snippets -> lower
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

# Channel-name noise around the artist's name.
_CHANNEL_NOISE = re.compile(
    r"\s*(-\s*topic|vevo|official|rasmiy|music|musiqa|channel|kanali|tv)\s*$",
    re.IGNORECASE,
)
# "Artist - Song", "Artist – Song", "Artist | Song".
_TITLE_SPLIT = re.compile(r"\s+[-–—|]\s+")
# Featured artists / duets: "A feat. B", "A ft B", "A & B", "A, B", "A x B".
_FEATURING = re.compile(r"\s*(\bfeat\b\.?|\bft\b\.?|&|,|\sx\s|\sva\s).*$", re.IGNORECASE)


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


def clean_channel(channel: str) -> str:
    """"Shohruhxon - Topic" / "ShohruhxonVEVO" -> "Shohruhxon" (display form)."""
    name = (channel or "").strip()
    for _ in range(2):                       # "X Official Music" -> "X"
        name = _CHANNEL_NOISE.sub("", name).strip(" -|")
    return name or (channel or "").strip()


def _title_artist(title: str, query_tokens: list[str]) -> str:
    """Artist part of "Artist - Song" titles (normalized), or "" if none."""
    parts = _TITLE_SPLIT.split(title or "", maxsplit=1)
    if len(parts) < 2:
        return ""
    first, second = parts[0], parts[1]
    # "Song - Artist": the first part is just the query (the song's name).
    if query_tokens and _match_count(query_tokens, normalize(first)) >= len(query_tokens) \
            and _match_count(query_tokens, normalize(second)) < len(query_tokens):
        first = second
    first = _FEATURING.sub("", first)
    return normalize(first)


def _artist_key(item: dict[str, Any], query_tokens: list[str]) -> str:
    """Who sings it: from the title if it says, else from the channel name."""
    return _title_artist(item.get("title", ""), query_tokens) or \
        normalize(clean_channel(item.get("uploader", "")))


def _artist_hint(item: dict[str, Any]) -> str:
    """Channel name to show next to a title that does not name the artist."""
    title = item.get("title", "")
    if _TITLE_SPLIT.search(title):
        return ""
    channel = clean_channel(item.get("uploader", ""))
    if not channel or normalize(channel) in normalize(title):
        return ""
    return channel


def _credible(item: dict[str, Any]) -> bool:
    """Worth a "one per singer" slot: says who sings, or comes from the singer.

    Fan re-uploads ("Shoxrux Chilparchin💔" on a random channel, 0:23)
    would otherwise each count as a new "artist" and push the original down.
    """
    if 0 < int(item.get("duration") or 0) < SHORT_SECONDS:
        return False
    title = item.get("title", "")
    if _TITLE_SPLIT.search(title):
        return True
    channel = (item.get("uploader") or "").lower()
    return _has_any(channel, _OFFICIAL_CHANNEL) or _has_any(normalize(title), _OFFICIAL_TITLE)


def _is_artist_query(items: list[dict[str, Any]], query_tokens: list[str]) -> bool:
    """True when the query names the singer ("Ozodbek Nazarbekov"), not a song.

    Then most "Artist - Song" titles carry the query in their artist part;
    spreading over "artists" would only lift fan uploads and interviews.
    """
    if not query_tokens or not items:
        return False
    hits = sum(
        1 for it in items
        if _match_count(query_tokens, _title_artist(it.get("title", ""), [])) >= len(query_tokens)
    )
    return hits >= max(2, int(len(items) * 0.3))


def _one_per_artist(items: list[dict[str, Any]], query_tokens: list[str]) -> list[dict[str, Any]]:
    """Within each match level: every artist's best version first, then the rest."""
    out: list[dict[str, Any]] = []
    level: list[dict[str, Any]] = []

    def flush() -> None:
        seen: set[str] = set()
        firsts, rest = [], []
        for it in level:
            key = _artist_key(it, query_tokens)
            if not key or key in seen or not _credible(it):
                rest.append(it)
            else:
                firsts.append(it)
                seen.add(key)
        out.extend(firsts + rest)
        level.clear()

    current = None
    for it in items:
        if it["_matched"] != current:
            flush()
            current = it["_matched"]
        level.append(it)
    flush()
    return out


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
        if 0 < int(item.get("duration") or 0) < SHORT_SECONDS:  # Shorts / snippets
            value -= 8
        if not wants_demoted and _has_any(title, _DEMOTE):
            value -= 8
        if not wants_excluded and _has_any(title, _EXCLUDE):
            value -= 10
            if _has_any(title, _NO_VOCALS):
                value -= 25
        item["_matched"] = matched
        return matched, value

    ordered = [item for _pos, item in sorted(enumerate(items), key=score, reverse=True)]
    songs = [i for i in ordered if not i["is_album"]]
    artist_query = _is_artist_query(songs, q_tokens)
    if not artist_query:                      # a song title: one per singer first
        songs = _one_per_artist(songs, q_tokens)
    albums = [i for i in ordered if i["is_album"]]
    ordered = albums + songs if wants_album else songs + albums
    for item in ordered:
        for key in ("_title", "_channel", "_matched"):
            item.pop(key, None)
        hint = _artist_hint(item)
        if hint and artist_query and \
                _match_count(q_tokens, normalize(item.get("title", ""))) >= len(q_tokens):
            hint = ""                         # "Ozodbek Nazarbekov Mendurman" says it
        if hint:
            item["artist_hint"] = hint
    return ordered


__all__ = ["rank_results", "normalize", "clean_channel", "ALBUM_SECONDS", "MAX_SECONDS", "SHORT_SECONDS"]
