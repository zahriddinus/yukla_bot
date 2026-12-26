"""Photo posts through gallery-dl: command line and error mapping."""
from pathlib import Path

from services import gallery


def test_error_key_mapping():
    assert gallery._error_key("HttpError: '401 Unauthorized' for 'https://x/api'") == "login_required"
    assert gallery._error_key("NotFoundError: Requested pin could not be found") == "video_unavailable"
    assert gallery._error_key("Unsupported URL 'https://example.com'") == "unsupported_url"
    assert gallery._error_key("something odd") == "image_failed"


def test_command_limits_and_escapes_name():
    cmd = gallery._command("https://pin.it/x", Path("/tmp/dl"), "a{b}")
    assert cmd[1:3] == ["-m", "gallery_dl"]
    assert cmd[-1] == "https://pin.it/x"
    assert cmd[cmd.index("--range") + 1] == f"1-{gallery.MAX_IMAGES}"
    # Literal braces in the file name must not become format fields.
    assert cmd[cmd.index("--filename") + 1].startswith("a{{b}}_g")
    # Only images: videos of mixed posts are left to yt-dlp.
    assert "mp4" not in cmd[cmd.index("--filter") + 1]


def test_outputs_are_in_post_order(tmp_path):
    for n in ("02", "10", "01"):
        (tmp_path / f"post_g{n}.jpg").write_bytes(b"x")
    (tmp_path / "other_g01.jpg").write_bytes(b"x")
    names = [p.name for p in gallery._outputs(tmp_path, "post")]
    assert names == ["post_g01.jpg", "post_g02.jpg", "post_g10.jpg"]


def test_installed():
    assert gallery.available()
