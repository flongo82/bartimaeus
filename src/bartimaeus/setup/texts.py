"""What the setup says, in the languages it has: data files, not code.

One JSON file per language in `texts/`. Every file has the same keys as the
English one, and each sentence the same {placeholders}: the tests check it.
A language without a file gets English.
"""

from __future__ import annotations

import json
import string
from functools import cache
from importlib import resources
from typing import Any

from bartimaeus.languages import language_code

FORMAT = 1
FALLBACK = "en"


class SetupTexts:
    def __init__(self, data: dict[str, Any]) -> None:
        if data.get("format") != FORMAT:
            raise ValueError(f"setup texts of format {data.get('format')!r}, not {FORMAT}")
        self.code = str(data["language"])
        self.piper_voice = str(data["piper_voice"])
        self._texts = {k: v for k, v in data.items() if isinstance(v, str)}

    def __call__(self, key: str, /, **values: Any) -> str:
        return self._texts[key].format(**values)

    def keys(self) -> frozenset[str]:
        return frozenset(self._texts)

    def placeholders(self, key: str) -> frozenset[str]:
        return frozenset(
            name for _, name, _, _ in string.Formatter().parse(self._texts[key]) if name
        )

    def page(self) -> dict[str, str]:
        """What the page shows by itself, without asking the installer."""
        return {k: v for k, v in self._texts.items() if k.startswith("page_")}


def available() -> tuple[str, ...]:
    folder = resources.files("bartimaeus.setup") / "texts"
    return tuple(
        sorted(f.name.removesuffix(".json") for f in folder.iterdir() if f.name.endswith(".json"))
    )


@cache
def _load(code: str) -> SetupTexts:
    path = resources.files("bartimaeus.setup") / "texts" / f"{code}.json"
    return SetupTexts(json.loads(path.read_text(encoding="utf-8")))


def setup_texts(tag: str | None) -> SetupTexts:
    """The texts in this language, or in English if the setup does not speak it yet."""
    code = language_code(tag) if tag else FALLBACK
    return _load(code if code in available() else FALLBACK)


def browser_language(accept_language: str | None) -> str | None:
    """The first language of a browser's Accept-Language that the setup speaks."""
    for part in (accept_language or "").split(","):
        tag = part.split(";")[0].strip()
        if tag and tag != "*" and language_code(tag) in available():
            return language_code(tag)
    return None
