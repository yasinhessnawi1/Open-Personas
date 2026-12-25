"""Every bell entry the API writes has a text in the web app.

The API stores a key and the web app looks the sentence up. A key without a sentence was
shown as "your persona has an update", which hid a dropped event from the person.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_PACKAGES = Path(__file__).resolve().parents[4]
_TEXTS = _PACKAGES / "web" / "src" / "i18n" / "messages" / "en.json"
_KEY = re.compile(r'"(notifications\.[\w.]+)"')


def _keys_the_api_writes() -> set[str]:
    sources = (_PACKAGES / "api" / "src" / "persona_api").rglob("*.py")
    return {key for path in sources for key in _KEY.findall(path.read_text(encoding="utf-8"))}


def _has_text(texts: object, key: str) -> bool:
    for part in key.split("."):
        texts = texts.get(part) if isinstance(texts, dict) else None
    return isinstance(texts, str) and bool(texts)


def test_every_bell_text_exists() -> None:
    texts = json.loads(_TEXTS.read_text(encoding="utf-8"))
    keys = _keys_the_api_writes()

    assert "notifications.event_trigger.dropped" in keys  # the search still finds them
    assert [key for key in sorted(keys) if not _has_text(texts, key)] == []
