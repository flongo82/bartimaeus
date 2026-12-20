"""What the setup says, in the languages it has: data files, not code.

One JSON file per language in `texts/`. Every file has the same keys as the
English one, and each sentence the same {placeholders}: the tests check it
for these, `check` for those prepared for a house (see `translate`), kept in
the `setup` folder of the house's prepared languages. A language without a
file gets English.
"""

from __future__ import annotations

import json
import logging
import string
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from bartimaeus.languages import language_code, prepared_folder

FORMAT = 1
FALLBACK = "en"
# The folder, among the house's prepared languages, of the setup's texts.
PREPARED = "setup"

_LOGGER = logging.getLogger(__name__)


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


def _shipped() -> tuple[str, ...]:
    folder = resources.files("bartimaeus.setup") / "texts"
    return tuple(
        sorted(f.name.removesuffix(".json") for f in folder.iterdir() if f.name.endswith(".json"))
    )


def prepared_texts_folder() -> Path | None:
    """Where the texts prepared for this house are kept, if anywhere."""
    folder = prepared_folder()
    return folder / PREPARED if folder is not None else None


def available() -> tuple[str, ...]:
    """The languages the setup speaks: those it comes with, and those prepared."""
    folder = prepared_texts_folder()
    found = set()
    if folder is not None and folder.is_dir():
        found = {path.stem for path in folder.glob("*.json")}
    return tuple(sorted(set(_shipped()) | found))


@cache
def _load(code: str) -> SetupTexts:
    path = resources.files("bartimaeus.setup") / "texts" / f"{code}.json"
    return SetupTexts(json.loads(path.read_text(encoding="utf-8")))


def check(texts: SetupTexts, reference: SetupTexts) -> None:
    """The same keys as the reference, each with the same placeholders; ValueError if not."""
    if missing := reference.keys() - texts.keys():
        raise ValueError(f"missing keys {sorted(missing)}")
    if unknown := texts.keys() - reference.keys():
        raise ValueError(f"unknown keys {sorted(unknown)}")
    for key in sorted(reference.keys()):
        if (theirs := texts.placeholders(key)) != (ours := reference.placeholders(key)):
            raise ValueError(f"{key!r} has the placeholders {sorted(theirs)}, not {sorted(ours)}")


def prepared(code: str) -> SetupTexts | None:
    """The texts prepared for this house in a language, if there are and they pass `check`."""
    folder = prepared_texts_folder()
    if folder is None or not code.isalpha():
        return None
    path = folder / f"{code}.json"
    try:
        texts = SetupTexts(json.loads(path.read_text(encoding="utf-8")))
        check(texts, _load(FALLBACK))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError) as err:
        # Prepared again at the next setup.
        _LOGGER.warning("Setup texts %s not usable: %s", path, err)
        return None
    return texts


def setup_texts(tag: str | None) -> SetupTexts:
    """The texts in this language, or in English if the setup does not speak it yet."""
    code = language_code(tag) if tag else FALLBACK
    if code in _shipped():
        return _load(code)
    return prepared(code) or _load(FALLBACK)


def browser_language(accept_language: str | None) -> str | None:
    """The first language of a browser's Accept-Language that the setup speaks."""
    for part in (accept_language or "").split(","):
        tag = part.split(";")[0].strip()
        if tag and tag != "*" and language_code(tag) in available():
            return language_code(tag)
    return None
