"""services.downloader.quality_format: picked quality must fit 50 MB together with audio."""

from services.downloader import VIDEO_QUALITIES, quality_format

MB = 1024 * 1024


def video(fid, height, size, codec="avc1.4d401e"):
    return {"format_id": fid, "url": "u", "height": height, "width": height * 16 // 9,
            "vcodec": codec, "acodec": "none", "ext": "mp4", "filesize": size,
            "protocol": "https"}


def audio(fid, size, abr):
    return {"format_id": fid, "url": "u", "vcodec": "none", "acodec": "mp4a.40.2",
            "ext": "m4a", "filesize": size, "abr": abr, "protocol": "https"}


SHORT = [  # a 4-minute clip
    video("160", 144, 2 * MB), video("133", 240, 5 * MB), video("134", 360, 9 * MB),
    video("135", 480, 15 * MB), video("136", 720, 28 * MB), video("137", 1080, 60 * MB),
    video("248", 1080, 30 * MB, codec="vp9"), audio("140", 4 * MB, 129), audio("139", 1.5 * MB, 48),
]

LONG = [  # a 25-minute concert: the 128k audio alone is ~25 MB
    video("160", 144, 12 * MB), video("133", 240, 25 * MB), video("134", 360, 45 * MB),
    video("136", 720, 150 * MB), audio("140", 25 * MB, 129),
]


def pick(quality, formats):
    chosen = list(quality_format(quality)({"formats": formats}))
    assert len(chosen) == 1
    return chosen[0]


def test_unknown_quality_means_default():
    assert quality_format(None) is None
    assert quality_format("999") is None
    assert set(VIDEO_QUALITIES) == {"240", "360", "480", "720", "best"}


def test_exact_quality_with_best_audio():
    chosen = pick("480", SHORT)
    assert chosen["format_id"] == "135+140"
    assert chosen["height"] == 480


def test_best_skips_too_big_and_non_h264():
    # 1080p avc1 is 60 MB -> too big; the vp9 1080p is never used (old phones).
    assert pick("best", SHORT)["format_id"] == "136+140"


def test_long_video_steps_down_until_the_sum_fits():
    chosen = pick("720", LONG)
    total = sum(f["filesize"] for f in chosen["requested_formats"])
    assert total <= 48 * MB
    assert chosen["height"] == 144          # 240p + 25 MB audio = 50 MB: too big


def test_lower_bitrate_audio_used_when_it_allows_more_video():
    formats = LONG + [audio("139", 9 * MB, 48)]
    chosen = pick("720", formats)
    assert chosen["format_id"] == "133+139"  # 240p fits with the 48k audio


def test_nothing_fits_still_returns_smallest():
    huge = [video("137", 1080, 900 * MB), audio("140", 100 * MB, 129)]
    assert pick("best", huge)["format_id"] == "137+140"
