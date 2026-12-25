"""Small pure helpers: health, media documents, speech parsing, recognizer windows, URLs."""

import time
from types import SimpleNamespace as NS

from services.downloader import detect_platform, is_url
from services.health import cookie_status, is_sign_in_error
from services.recognizer import fmt_offset, window_offsets
from services.speech import _best_transcript


# --- health ---------------------------------------------------------------- #
def write_cookies(tmp_path, lines):
    path = tmp_path / "cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n" + "\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_cookie_status_reads_httponly_login_cookies(tmp_path):
    soon = int(time.time()) + 5 * 86400
    later = int(time.time()) + 300 * 86400
    path = write_cookies(tmp_path, [
        f"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t{soon}\t__Secure-3PSID\tx",
        f".youtube.com\tTRUE\t/\tTRUE\t{later}\tSID\ty",
        f".youtube.com\tTRUE\t/\tTRUE\t{later}\tPREF\tz",
    ])
    status = cookie_status(path)
    assert status.present and status.logged_in
    assert 4 < status.days_left < 6           # the earliest login cookie counts


def test_cookie_status_without_login(tmp_path):
    path = write_cookies(tmp_path, [f".youtube.com\tTRUE\t/\tTRUE\t{int(time.time()) + 999}\tPREF\tz"])
    status = cookie_status(path)
    assert status.present and not status.logged_in
    assert not cookie_status(tmp_path / "missing.txt").present


def test_sign_in_error_detection():
    assert is_sign_in_error("ERROR: [youtube] x: Sign in to confirm you’re not a bot")
    assert not is_sign_in_error("ERROR: Video unavailable")


# --- media sent as a file -------------------------------------------------- #
def test_document_media_kind():
    from handlers.effects import document_media_kind as kind

    assert kind(NS(mime_type="audio/mpeg", file_name="a.mp3")) == "audio"
    assert kind(NS(mime_type="video/mp4", file_name="v.mp4")) == "video"
    assert kind(NS(mime_type="application/octet-stream", file_name="Song.M4A")) == "audio"
    assert kind(NS(mime_type="application/pdf", file_name="doc.pdf")) is None
    assert kind(None) is None


# --- speech ---------------------------------------------------------------- #
def test_best_transcript():
    payload = {"results": [{"alternatives": [{"transcript": " yulduz usmonova "}]}]}
    assert _best_transcript(payload) == "yulduz usmonova"
    assert _best_transcript({}) == ""


# --- recognizer ------------------------------------------------------------ #
def test_window_offsets():
    assert window_offsets(10) == [0.0]
    offsets = window_offsets(180)
    assert offsets[0] == 0.0 and len(offsets) >= 2
    assert offsets[-1] <= 180
    assert fmt_offset(75.4) == "1:15"


# --- links ----------------------------------------------------------------- #
def test_platform_detection():
    assert detect_platform("https://youtu.be/abc") == "youtube"
    assert detect_platform("https://www.instagram.com/reel/x/") == "instagram"
    assert detect_platform("https://vm.tiktok.com/x") == "tiktok"
    assert detect_platform("https://example.com") == "other"
    assert is_url("https://example.com") and not is_url("salom")
