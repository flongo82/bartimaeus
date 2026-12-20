"""The languages Bartimaeus speaks. See `base` for what a language pack holds.

The packs that come with Bartimaeus are in `packs/`, one JSON file for each
language. Those Bartimaeus prepared for a house (see `prepare`) are in the
folder given to `use_folder`. There are no words of any language in the code.
"""

from __future__ import annotations

import json
import logging
from importlib import resources
from pathlib import Path

from bartimaeus.languages.base import Language, PackError

__all__ = [
    "LANGUAGES",
    "Language",
    "PackError",
    "UnsupportedLanguage",
    "available_languages",
    "get_language",
    "language_code",
    "prepared_folder",
    "resolve_language",
    "use_folder",
]

_LOGGER = logging.getLogger(__name__)
_INSTANCES: dict[str, Language] = {}
# Where the packs prepared for this house are (see `use_folder`).
_folder: Path | None = None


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


def use_folder(folder: Path | None) -> None:
    """Also use the packs prepared in `folder` (a missing folder has none)."""
    global _folder
    _folder = folder
    for code in [c for c in _INSTANCES if c not in LANGUAGES]:
        del _INSTANCES[code]


def prepared_folder() -> Path | None:
    """Where the words prepared for this house are kept (see `use_folder`)."""
    return _folder


def available_languages() -> tuple[str, ...]:
    """The languages Bartimaeus speaks: those it comes with, and those prepared."""
    prepared = set()
    if _folder is not None and _folder.is_dir():
        prepared = {path.stem for path in _folder.glob("*.json")}
    return tuple(sorted(set(LANGUAGES) | prepared))


def language_code(tag: str) -> str:
    """The bare code of a language tag: "it" for "it", "it-IT" or "IT_it"."""
    return tag.strip().replace("_", "-").split("-")[0].lower()


def get_language(tag: str) -> Language:
    """The pack for a language code or tag: "it", "en", "en-GB" (the region is ignored)."""
    code = language_code(tag)
    if code not in _INSTANCES:
        if code in LANGUAGES:
            text = (resources.files(__package__) / "packs" / f"{code}.json").read_text("utf-8")
            _INSTANCES[code] = Language.from_pack(json.loads(text), code=code)
        elif (prepared := _prepared(code)) is not None:
            _INSTANCES[code] = prepared
        else:
            raise UnsupportedLanguage(
                f"Bartimaeus doesn't speak {tag!r} yet "
                f"(available: {', '.join(available_languages())})"
            )
    return _INSTANCES[code]


def _prepared(code: str) -> Language | None:
    """The pack prepared for this house, if there is one and it can be used."""
    if _folder is None or not code.isalpha():
        return None
    path = _folder / f"{code}.json"
    try:
        return Language.from_pack(json.loads(path.read_text(encoding="utf-8")), code=code)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as err:
        # PackError and JSON errors are ValueErrors: it will be prepared again.
        _LOGGER.warning("Language pack %s not usable: %s", path, err)
        return None


def resolve_language(requested: str | None, house: str | None) -> Language:
    """The language to speak: the one requested (BARTIMAEUS_LANGUAGE), else the house's."""
    if requested:
        return get_language(requested)
    if not house:
        raise UnsupportedLanguage(
            "The house does not say which language it speaks: set BARTIMAEUS_LANGUAGE "
            f"(available: {', '.join(available_languages())})"
        )
    try:
        return get_language(house)
    except UnsupportedLanguage as err:
        raise UnsupportedLanguage(
            f"{err}. Set BARTIMAEUS_LANGUAGE to choose one of them."
        ) from None
