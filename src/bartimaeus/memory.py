"""What Bartimaeus learns about a house: the words speech recognition gets wrong.

Every house has its own names, and every speech recognizer its own mistakes
with them: Whisper wrote "seranda" for "serranda" and "C." for "sì". Nobody
writes these down by hand. Bartimaeus learns them from use:

- a correction is first a candidate: Bartimaeus guessed it, and asked;
- each time the user confirms a command that needed it, it gains a
  confirmation; at two it is trusted, and used without asking again;
- a "no" to a command that needed it forgets it at once;
- a correction learned in the guided tests at installation is trusted at once:
  the user was asked to say exactly that sentence.

The memory only proposes: a corrected command still goes through Home
Assistant's recognizer and Bartimaeus's policy like any other.

One file for each house, written whole to a temporary file and then renamed,
so a crash never leaves half of it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, cast

_LOGGER = logging.getLogger(__name__)

# "name": a word of a command ("seranda" for "serranda").
# "answer": the answer to a confirmation ("c" for "sì").
Kind = Literal["name", "answer"]
# "use": from a confirmed command. "warm_up": from the guided tests.
Source = Literal["use", "warm_up"]

KINDS: tuple[Kind, ...] = ("name", "answer")
SOURCES: tuple[Source, ...] = ("use", "warm_up")
# Confirmations a correction learned from use needs to be trusted.
TRUSTED_AT = 2
# Past this many, the corrections seen longest ago are forgotten first.
MAX_ENTRIES = 500
VERSION = 1


@dataclass
class Correction:
    heard: str
    meant: str
    kind: Kind
    confirmations: int = 0
    source: Source = "use"
    # Seconds since the epoch.
    last_seen: float = 0.0

    @property
    def trusted(self) -> bool:
        return self.source == "warm_up" or self.confirmations >= TRUSTED_AT


class HouseMemory:
    """The corrections learned in one house, kept in one file (or only in memory)."""

    def __init__(self, path: Path | None, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        self._entries: dict[tuple[Kind, str, str], Correction] = {}
        if path is not None:
            self._load(path)

    def __len__(self) -> int:
        return len(self._entries)

    def entries(self) -> list[Correction]:
        return sorted(self._entries.values(), key=lambda c: (c.kind, c.heard, c.meant))

    def confirm(
        self, kind: Kind, heard: str, meant: str, *, source: Source = "use"
    ) -> Correction | None:
        """One more confirmation: the user said yes to a command that needed it."""
        heard, meant = _clean(heard), _clean(meant)
        if not heard or not meant or heard == meant:
            return None
        key = (kind, heard, meant)
        entry = self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = Correction(heard, meant, kind)
        entry.confirmations += 1
        if source == "warm_up":
            entry.source = "warm_up"
        entry.last_seen = self._clock()
        self._trim()
        self._save()
        return entry

    def deny(self, kind: Kind, heard: str, meant: str) -> bool:
        """The user said no to a command that needed it: forgotten at once."""
        removed = self._entries.pop((kind, _clean(heard), _clean(meant)), None)
        if removed is not None:
            self._save()
        return removed is not None

    def trusted(self, kind: Kind) -> dict[str, str]:
        """Heard -> meant, for the trusted corrections of a kind.

        If the same words were meant two ways, the one confirmed more often wins.
        """
        best: dict[str, Correction] = {}
        for entry in self._entries.values():
            if entry.kind != kind or not entry.trusted:
                continue
            current = best.get(entry.heard)
            if current is None or _rank(entry) > _rank(current):
                best[entry.heard] = entry
        return {heard: entry.meant for heard, entry in best.items()}

    def _trim(self) -> None:
        excess = len(self._entries) - MAX_ENTRIES
        if excess > 0:
            oldest = sorted(self._entries.items(), key=lambda item: item[1].last_seen)
            for key, _ in oldest[:excess]:
                del self._entries[key]

    def _load(self, path: Path) -> None:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as err:
            _LOGGER.warning("Cannot read the house memory %s: %s", path, err)
            return
        try:
            data = json.loads(text)
            entries = list(_parse(data))
        except (ValueError, TypeError, KeyError) as err:
            # Kept aside, not overwritten: someone may want to look at it.
            aside = path.with_name(path.name + ".corrupt")
            _LOGGER.warning("House memory %s unreadable (%s): set aside as %s", path, err, aside)
            with contextlib.suppress(OSError):
                path.replace(aside)
            return
        for entry in entries:
            self._entries[(entry.kind, entry.heard, entry.meant)] = entry

    def _save(self) -> None:
        if self.path is None:
            return
        data = {"version": VERSION, "corrections": [asdict(e) for e in self.entries()]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    json.dump(data, file, ensure_ascii=False, indent=1)
                os.replace(temporary, self.path)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
        except OSError as err:
            # Not worth failing a command for: the correction is kept in memory.
            _LOGGER.warning("Cannot write the house memory %s: %s", self.path, err)


def _parse(data: object) -> Iterable[Correction]:
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise ValueError("not a house memory of this version")
    for item in data["corrections"]:
        kind, source = item["kind"], item.get("source", "use")
        if kind not in KINDS or source not in SOURCES:
            raise ValueError(f"unknown kind or source: {kind!r}, {source!r}")
        heard, meant = _clean(str(item["heard"])), _clean(str(item["meant"]))
        if not heard or not meant:
            raise ValueError("empty correction")
        yield Correction(
            heard,
            meant,
            cast(Kind, kind),
            confirmations=int(item.get("confirmations", 0)),
            source=cast(Source, source),
            last_seen=float(item.get("last_seen", 0.0)),
        )


def _clean(text: str) -> str:
    return " ".join(text.lower().split())


def _rank(entry: Correction) -> tuple[bool, int, float]:
    return (entry.source == "warm_up", entry.confirmations, entry.last_seen)
