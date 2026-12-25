"""Every language has every key, with the same {placeholders} (a missing one crashes .format)."""

import json
import re
import string
from pathlib import Path

LOCALES = Path(__file__).resolve().parent.parent / "locales"
FIELD = re.compile(r"(?<!\{)\{([a-zA-Z_][a-zA-Z0-9_]*)\}(?!\})")


def load(lang):
    return json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))


def fields(text):
    return {name for _lit, name, _spec, _conv in string.Formatter().parse(text) if name}


def test_same_keys_in_all_languages():
    uz, ru, en = load("uz"), load("ru"), load("en")
    assert set(uz) == set(ru) == set(en), (
        f"uz-ru: {set(uz) ^ set(ru)}, uz-en: {set(uz) ^ set(en)}"
    )


def test_same_placeholders_in_all_languages():
    uz, ru, en = load("uz"), load("ru"), load("en")
    bad = [k for k in uz if not (fields(uz[k]) == fields(ru[k]) == fields(en[k]))]
    assert not bad, f"placeholder mismatch: {bad}"


def test_used_keys_exist():
    """Keys used in code as _("key") / translator.t(lang, "key") are defined."""
    root = LOCALES.parent
    uz = load("uz")
    used = set()
    pattern = re.compile(r"""(?:\b_|translator\.t\([^,]+,)\(\s*["']([a-z0-9_]+)["']""")
    simple = re.compile(r"""\b_\(\s*["']([a-z0-9_]+)["']""")
    for path in list((root / "handlers").glob("*.py")) + list((root / "services").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        used |= set(simple.findall(text)) | set(pattern.findall(text))
    missing = sorted(k for k in used if k not in uz)
    assert not missing, f"keys used in code but missing in locales: {missing}"


def test_report_renders():
    from services.daily_report import render

    data = {"day": "25.12.2026", "users_total": 8, "users_new": 1, "users_active": 3,
            "users_blocked": 0, "dl_total": 10, "dl_done": 9, "dl_failed": 1, "dl_prev": 5,
            "recognized": 2, "platforms": [("youtube", 6), ("instagram", 4)],
            "kinds": {"audio": 4, "video": 6}, "errors": [("timeout", 1)],
            "yt_alert": "", "yt_probe": ""}
    for lang in ("uz", "ru", "en"):
        text = render(data, lang)
        assert "25.12.2026" in text and "+100%" in text and "youtube 6" in text
