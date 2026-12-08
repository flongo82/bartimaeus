"""The languages Bartimaeus speaks. See `base.Language` for what a language pack holds.

To add a language: copy `en.py`, translate it, and add the class to `_PACKS`.
"""

from __future__ import annotations

from bartimaeus.languages.base import Language
from bartimaeus.languages.en import English
from bartimaeus.languages.it import Italian

__all__ = ["LANGUAGES", "Language", "UnsupportedLanguage", "get_language", "resolve_language"]

_PACKS: dict[str, type[Language]] = {pack.code: pack for pack in (English, Italian)}
_INSTANCES: dict[str, Language] = {}

LANGUAGES: tuple[str, ...] = tuple(sorted(_PACKS))


class UnsupportedLanguage(ValueError):
    """Bartimaeus does not speak this language yet."""


def get_language(tag: str) -> Language:
    """The pack for a language code or tag: "it", "en", "en-GB" (the region is ignored)."""
    code = tag.strip().replace("_", "-").split("-")[0].lower()
    if code not in _PACKS:
        raise UnsupportedLanguage(
            f"Bartimaeus doesn't speak {tag!r} yet (available: {', '.join(LANGUAGES)})"
        )
    if code not in _INSTANCES:
        _INSTANCES[code] = _PACKS[code]()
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
