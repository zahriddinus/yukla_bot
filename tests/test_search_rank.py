"""services.search_rank: cleaning and ordering YouTube search results."""

from services.search_rank import ALBUM_SECONDS, MAX_SECONDS, clean_channel, normalize, rank_results


def item(title, uploader="", duration=240):
    return {"title": title, "uploader": uploader, "duration": duration, "url": title}


def titles(results):
    return [r["title"] for r in results]


def test_normalize_cyrillic_and_apostrophes():
    assert normalize("Шохрух — O‘zbekiston!") == "shoxrux ozbekiston"
    assert normalize("Ulug'bek") == "ulugbek"


def test_clean_channel_strips_noise():
    assert clean_channel("Shohruhxon - Topic") == "Shohruhxon"
    assert clean_channel("ShohruhxonVEVO") == "Shohruhxon"
    assert clean_channel("Ozodbek Nazarbekov Official") == "Ozodbek Nazarbekov"
    assert clean_channel("RizaNovaUZ") == "RizaNovaUZ"


def test_drops_unrelated_and_too_long():
    results = rank_results("Bevafo", [
        item("Shohruhxon - Bevafo"),
        item("Something else entirely", "Random"),
        item("Bevafo 10 hours loop", duration=MAX_SECONDS + 1),
        item("Munisa Rizayeva - Bevafo"),
    ])
    assert "Something else entirely" not in titles(results)
    assert all(r["duration"] <= MAX_SECONDS for r in results)


def test_minus_and_karaoke_sink_unless_asked():
    raw = [item("Chilparchin (minus)"), item("Shoxrux - Chilparchin")]
    assert titles(rank_results("Chilparchin", raw))[0] == "Shoxrux - Chilparchin"
    assert titles(rank_results("Chilparchin minus", raw))[0] == "Chilparchin (minus)"


def test_albums_after_songs_unless_album_query():
    raw = [item("Ozodbek Nazarbekov konsert 2024", duration=ALBUM_SECONDS + 600),
           item("Ozodbek Nazarbekov - Sarson")]
    songs_first = rank_results("Ozodbek Nazarbekov", raw)
    assert songs_first[0]["is_album"] is False and songs_first[-1]["is_album"] is True
    albums_first = rank_results("Ozodbek Nazarbekov albom", raw)
    assert albums_first[0]["is_album"] is True


def test_song_title_gives_each_singer_a_turn():
    raw = [
        item("Shohruhxon - Bevafo (Official Video)"),
        item("Shohruhxon - Bevafo (Live)"),
        item("Shohruhxon - Bevafo | lyrics"),
        item("Munisa Rizayeva - Bevafo"),
        item("Jasurbek Mavlonov - Bevafo"),
    ]
    first_three = titles(rank_results("Bevafo", raw))[:3]
    singers = {t.split(" - ")[0] for t in first_three}
    assert singers == {"Shohruhxon", "Munisa Rizayeva", "Jasurbek Mavlonov"}


def test_artist_query_keeps_that_artists_songs_together():
    raw = [item(f"Ozodbek Nazarbekov - Song {i}") for i in range(5)]
    raw.append(item("Ozodbek Nazarbekov: interview", "POMI UZ", duration=500))
    ranked = titles(rank_results("Ozodbek Nazarbekov", raw))
    assert ranked[:5] == [f"Ozodbek Nazarbekov - Song {i}" for i in range(5)]


def test_artist_hint_only_when_title_lacks_singer():
    results = rank_results("Onajon", [
        item("Onajon (official video)", "Yulduz Usmonova Official"),
        item("Sardor Rahimxon - Onajon", "Sardor Rahimxon"),
    ])
    hints = {r["title"]: r.get("artist_hint") for r in results}
    assert hints["Onajon (official video)"] == "Yulduz Usmonova"
    assert hints["Sardor Rahimxon - Onajon"] is None


def test_shorts_demoted():
    ranked = rank_results("Chilparchin", [
        item("Shoxrux Chilparchin💔", "fan", duration=23),
        item("Shoxrux - Chilparchin", "Shoxrux", duration=248),
    ])
    assert ranked[0]["duration"] == 248
