"""The Mini App's own words: app.js writes them in Russian inside tx("…") / N_("…") (and the forms of plural()), and the
Russian text is the key of their translation, `webapp.tx.<text>`, in every locale file."""
import json
import re
from pathlib import Path

import pytest

from app.bot.i18n import load_locale

APP_JS = Path(__file__).resolve().parent.parent / "app" / "webapp" / "static" / "app.js"
LITERAL = r'"((?:[^"\\]|\\.)*)"'
MARKED = re.compile(rf"\b(?:tx|N_)\({LITERAL}")
PLURAL = re.compile(rf"\bplural\([^,()]+(?:\([^()]*\))?[^,()]*, {LITERAL}, {LITERAL}, {LITERAL}\)")
PLACEHOLDER = re.compile(r"\{\d+\}")


def _texts() -> set[str]:
    source = APP_JS.read_text(encoding="utf-8")
    texts = {json.loads(f'"{match}"') for match in MARKED.findall(source)}
    texts |= {"|".join(json.loads(f'"{form}"') for form in forms) for forms in PLURAL.findall(source)}
    return texts


def test_the_scan_finds_the_app_texts():
    texts = _texts()
    assert len(texts) > 400
    assert "Подать номер" in texts and "участник|участника|участников" in texts


@pytest.mark.parametrize("language", ["en", "kz"])
def test_every_app_text_is_translated_with_the_same_placeholders(language):
    strings = load_locale(language)
    for text in _texts():
        translated = strings.get(f"webapp.tx.{text}")
        assert translated, f"{language}: no translation for {text!r}"
        assert sorted(PLACEHOLDER.findall(translated)) == sorted(PLACEHOLDER.findall(text)), f"{language}: {text!r}"
        if "|" in text and language == "en":
            assert len(translated.split("|")) == 2, f"en plural needs one|many: {text!r}"


def test_no_translation_is_left_over():
    texts = _texts()
    stale = [key for key in load_locale("en") if key.startswith("webapp.tx.") and key[len("webapp.tx."):] not in texts]
    assert stale == []
