"""The languages Bartimaeus speaks. See `base` for what a language pack holds.

The packs that come with Bartimaeus are in `packs/`, one JSON file for each
language. There are no words of any language in the code.
"""

from __future__ import annotations

import json
from importlib import resources

from bartimaeus.languages.base import Language, PackError

__all__ = [
    "LANGUAGES",
    "Language",
    "PackError",
    "UnsupportedLanguage",
    "get_language",
    "resolve_language",
]

_INSTANCES: dict[str, Language] = {}


def _shipped() -> tuple[str, ...]:
    folder = resources.files(__package__) / "packs"
    return tuple(
        sorted(
            item.name.removesuffix(".json")
            for item in folder.iterdir()
            if item.name.endswith(".json")
        )
    )


LANGUAGES: tuple[str, ...] = _shipped()


class UnsupportedLanguage(ValueError):
    """Bartimaeus does not speak this language yet."""


def language_code(tag: str) -> str:
    """The bare code of a language tag: "it" for "it", "it-IT" or "IT_it"."""
    return tag.strip().replace("_", "-").split("-")[0].lower()


def get_language(tag: str) -> Language:
    """The pack for a language code or tag: "it", "en", "en-GB" (the region is ignored)."""
    code = language_code(tag)
    if code not in _INSTANCES:
        if code not in LANGUAGES:
            raise UnsupportedLanguage(
                f"Bartimaeus doesn't speak {tag!r} yet (available: {', '.join(LANGUAGES)})"
            )
        text = (resources.files(__package__) / "packs" / f"{code}.json").read_text("utf-8")
        _INSTANCES[code] = Language.from_pack(json.loads(text), code=code)
    return _INSTANCES[code]


def resolve_language(requested: str | None, house: str | None) -> Language:
    """The language to speak: the one requested (BARTIMAEUS_LANGUAGE), else the house's."""
    if requested:
        return get_language(requested)
    if not house:
        raise UnsupportedLanguage(
            "The house does not say which language it speaks: set BARTIMAEUS_LANGUAGE "
            f"(available: {', '.join(LANGUAGES)})"
        )
    try:
        return get_language(house)
    except UnsupportedLanguage as err:
        raise UnsupportedLanguage(
            f"{err}. Set BARTIMAEUS_LANGUAGE to choose one of them."
        ) from None
