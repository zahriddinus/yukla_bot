"""
handlers/discover.py — music discovery.

    /mood     pick a mood (😢 🔥 🌙 💕 🚗 🎉) -> a fresh list of fitting songs
    /foryou   personal picks from the user's playlist + download history

Both reuse the search result UI (handlers.search.show_results), so every
result can be downloaded with one tap.
"""

from __future__ import annotations

import logging
import random
from collections import Counter
from typing import Any, Callable

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database import AsyncSessionLocal, crud
from handlers.search import SearchFailed, search_songs, show_results
from services.task_manager import spawn
from utils.telegram import safe_edit, safe_send
from utils.text import clean_title, split_artist_title

logger = logging.getLogger(__name__)

router: Router = Router(name="discover")

# --------------------------------------------------------------------------- #
# /mood
# --------------------------------------------------------------------------- #
# mood -> {language -> search queries}. One query is picked at random each
# time, so pressing the same mood twice gives a different list.
MOODS: dict[str, dict[str, list[str]]] = {
    "sad": {
        "uz": ["dardli o'zbek qo'shiqlari", "o'zbek qo'shiqlari xafa", "uzbek sad songs 2026"],
        "ru": ["грустные песни 2026", "грустная музыка до слез", "грустные хиты"],
        "en": ["sad songs 2026", "songs to cry to", "sad pop hits"],
    },
    "energy": {
        "uz": ["o'zbek pop xitlar 2026", "tezkor o'zbek qo'shiqlari", "uzbek hits 2026"],
        "ru": ["энергичная музыка 2026", "русские хиты 2026", "бодрая музыка"],
        "en": ["upbeat pop hits 2026", "energetic songs", "feel good hits"],
    },
    "night": {
        "uz": ["tungi qo'shiqlar", "chill uzbek music", "uzbek lofi"],
        "ru": ["ночная музыка chill", "спокойная музыка", "lofi chill"],
        "en": ["late night chill songs", "lofi chill beats", "night drive chill"],
    },
    "love": {
        "uz": ["sevgi haqida qo'shiqlar", "o'zbek muhabbat qo'shiqlari", "romantic uzbek songs"],
        "ru": ["песни про любовь 2026", "романтичные песни", "песни о любви хиты"],
        "en": ["love songs 2026", "romantic songs", "love pop hits"],
    },
    "car": {
        "uz": ["mashinaga bass qo'shiqlar", "uzbek remix 2026", "car music bass boosted 2026"],
        "ru": ["музыка в машину бас 2026", "bass boosted 2026", "ремиксы в машину"],
        "en": ["car music bass boosted 2026", "driving songs", "bass boosted hits"],
    },
    "party": {
        "uz": ["to'y qo'shiqlari 2026", "o'zbek to'y xitlari", "uzbek dance hits"],
        "ru": ["танцевальные хиты 2026", "музыка для вечеринки", "клубные хиты"],
        "en": ["party hits 2026", "dance hits 2026", "club bangers"],
    },
}
MOOD_EMOJI = {"sad": "😢", "energy": "🔥", "night": "🌙", "love": "💕", "car": "🚗", "party": "🎉"}


def mood_keyboard(_: Callable[..., str]) -> InlineKeyboardMarkup:
    keys = list(MOODS)
    rows = [
        [
            InlineKeyboardButton(text=_(f"mood_{k}"), callback_data=f"mood:{k}")
            for k in keys[i : i + 2]
        ]
        for i in range(0, len(keys), 2)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("mood"))
async def cmd_mood(message: Message, _: Callable[..., str]) -> None:
    """Show the mood picker."""
    await message.answer(_("mood_title"), reply_markup=mood_keyboard(_))


@router.callback_query(F.data.startswith("mood:"))
async def on_mood(callback: CallbackQuery, _: Callable[..., str], lang: str) -> None:
    """Search songs for the chosen mood and show a pickable list."""
    await callback.answer()
    mood = (callback.data or "").split(":", 1)[1]
    if mood not in MOODS or callback.message is None:
        return
    queries = MOODS[mood].get(lang) or MOODS[mood]["en"]
    query = random.choice(queries)
    heading = _(f"mood_{mood}")
    message = callback.message

    async def job() -> None:
        status = await safe_send(message, _("search_searching"))
        try:
            results = await search_songs(query)
        except SearchFailed:
            if status is None or not await safe_edit(status, _("search_error")):
                await safe_send(message, _("search_error"))
            return
        results = results[:]
        random.shuffle(results)
        await show_results(message, heading, results, _, status=status)

    spawn(job())


# --------------------------------------------------------------------------- #
# /foryou — recommendations
# --------------------------------------------------------------------------- #
_SEED_ARTISTS = 3
_PER_ARTIST = 8
_MAX_PICKS = 10


def _norm(text: str) -> str:
    return clean_title(text).lower()


async def _user_taste(user_id: int) -> tuple[list[str], set[str]]:
    """(top artists, titles the user already knows) from playlist + history."""
    async with AsyncSessionLocal() as session:
        saved = await crud.get_saved_songs(session, user_id, limit=100)
        urls = await crud.recent_user_audio_urls(session, user_id, limit=60)
        cache = await crud.get_cached_audio_map(session, urls)

    artists: Counter[str] = Counter()
    known: set[str] = set()
    for song in saved:
        artist, title = split_artist_title(song.title or "", song.artist or "")
        if artist:
            artists[artist] += 2  # an explicit ❤️ weighs more than a download
        known.add(_norm(title))
    for row in cache.values():
        artist, title = split_artist_title(row.caption or "")
        if artist:
            artists[artist] += 1
        known.add(_norm(title))
    return [a for a, _n in artists.most_common(_SEED_ARTISTS)], known


async def build_recommendations(user_id: int) -> list[dict[str, Any]]:
    """Up to 10 fresh songs by the user's favourite artists (round-robin)."""
    seeds, known = await _user_taste(user_id)
    per_artist: list[list[dict[str, Any]]] = []
    for artist in seeds:
        try:
            hits = await search_songs(artist, limit=_PER_ARTIST)
        except SearchFailed:
            continue
        fresh = [h for h in hits if _norm(split_artist_title(h["title"], h.get("uploader", ""))[1]) not in known]
        random.shuffle(fresh)
        per_artist.append(fresh)

    picks: list[dict[str, Any]] = []
    seen: set[str] = set()
    while per_artist and len(picks) < _MAX_PICKS:
        for bucket in list(per_artist):
            if not bucket:
                per_artist.remove(bucket)
                continue
            hit = bucket.pop(0)
            if hit["url"] not in seen:
                seen.add(hit["url"])
                picks.append(hit)
    return picks[:_MAX_PICKS]


@router.message(Command("foryou"))
async def cmd_foryou(message: Message, _: Callable[..., str]) -> None:
    """Personal recommendations (falls back to the mood picker for new users)."""
    if message.from_user is None:
        return
    user_id = message.from_user.id

    async def job() -> None:
        status = await safe_send(message, _("foryou_thinking"))
        try:
            picks = await build_recommendations(user_id)
        except Exception:  # noqa: BLE001
            logger.exception("Recommendations failed for %s", user_id)
            picks = []
        if not picks:
            text = _("foryou_empty")
            if status is None or not await safe_edit(status, text, reply_markup=mood_keyboard(_)):
                await safe_send(message, text, reply_markup=mood_keyboard(_))
            return
        await show_results(message, _("foryou_title"), picks, _, status=status)

    spawn(job())


__all__ = ["router", "MOODS", "build_recommendations", "mood_keyboard"]
