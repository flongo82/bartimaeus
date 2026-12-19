"""The guided warm-up: a few sentences read aloud, to learn how this house's
speech recognition hears its names and its yes and no.

`bartimaeus setup` starts it on `bartimaeus serve` and follows how it goes.
While it is on, every sentence that reaches Bartimaeus is compared with the
one the user was asked to say, and nothing is executed: what speech
recognition got wrong goes into the house memory as coming from the
warm-up, so it is trusted at once. It ends after the last sentence, or
after a few minutes.

Only what was surely meant is learned: the words of a name that came out
different (an alignment of the two sentences, word by word), and a yes or a
no that did not sound like one.
"""

from __future__ import annotations

import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Literal, cast

from bartimaeus.dialog import parse_yes_no
from bartimaeus.fast_lane import MIN_MISHEARD
from bartimaeus.ha.catalog import Catalog
from bartimaeus.languages import Language
from bartimaeus.memory import HouseMemory

Kind = Literal["name", "yes", "no"]
KINDS: tuple[Kind, ...] = ("name", "yes", "no")
MAX_LINES = 12
MAX_LINE = 100
# How long a warm-up lasts at most, in seconds: then Bartimaeus works as usual.
DURATION = 600.0
# A different piece longer than this is a different sentence, not a misheard name.
MAX_SPAN = 3
# ...and so is one less alike than this (difflib's ratio): "cugina" for "cucina"
# is learned, "ciao" for "cucina" is not.
ALIKE = 0.75
# A misheard yes or no is a word or two, not a sentence.
MAX_ANSWER = 2
# Names chosen for the warm-up, at most.
MAX_NAMES = 6
# The kinds of device whose names are said most.
SPOKEN_DOMAINS = ("light", "cover", "switch", "climate", "fan", "media_player", "lock")


class WarmUpError(ValueError):
    """A warm-up that does not say what it should."""


@dataclass(frozen=True)
class Line:
    """What the user is asked to say, and what it is."""

    say: str
    kind: Kind


@dataclass(frozen=True)
class Heard:
    say: str
    heard: str
    # (heard, meant): what was learned from it.
    learned: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Prompts:
    """What Bartimaeus says during the warm-up, in the house's language."""

    next: str  # with {line}
    done: str


def lines_from_json(data: Any) -> list[Line]:
    if not isinstance(data, list) or not 0 < len(data) <= MAX_LINES:
        raise WarmUpError(f"lines must be a list of 1 to {MAX_LINES}")
    lines = []
    for item in data:
        if not isinstance(item, Mapping):
            raise WarmUpError("each line must be an object")
        say, kind = item.get("say"), item.get("kind")
        if not isinstance(say, str) or not say.strip() or len(say) > MAX_LINE:
            raise WarmUpError(f"each line must say something, at most {MAX_LINE} characters")
        if kind not in KINDS:
            raise WarmUpError(f"a line's kind must be one of {', '.join(KINDS)}")
        lines.append(Line(say.strip(), cast(Kind, kind)))
    return lines


def choose_names(catalog: Catalog, limit: int = MAX_NAMES) -> list[str]:
    """Names of the house to say: the ones that bring the most words not heard yet."""
    names = sorted(
        {
            entity.name
            for entity in catalog.entities.values()
            if entity.domain in SPOKEN_DOMAINS and entity.name and len(entity.name) <= MAX_LINE
        }
    )
    chosen: list[str] = []
    covered: set[str] = set()
    while names and len(chosen) < limit:
        best = max(names, key=lambda n: (len(set(_words(n)) - covered), -len(n)))
        if not set(_words(best)) - covered:
            break
        chosen.append(best)
        covered |= set(_words(best))
        names.remove(best)
    return chosen


def learned_from(line: Line, heard: str, language: Language) -> list[tuple[str, str]]:
    """(heard, meant): what speech recognition got wrong in this line."""
    if line.kind == "name":
        expected, got = _words(line.say), _words(heard)
        found = []
        matcher = SequenceMatcher(a=got, b=expected, autojunk=False)
        for op, i1, i2, j1, j2 in matcher.get_opcodes():
            if op != "replace" or i2 - i1 > MAX_SPAN or j2 - j1 > MAX_SPAN:
                continue
            said, meant, alike = _closest(got[i1:i2], expected[j1:j2])
            # A short word is too easily another word ("luci" for "luce"): it
            # would be put right in every sentence after.
            if alike >= ALIKE and min(len(said), len(meant)) >= MIN_MISHEARD:
                found.append((said, meant))
        return found
    understood = parse_yes_no(heard, language)
    meant = line.kind == "yes"
    if understood is meant or not 0 < len(_words(heard)) <= MAX_ANSWER:
        return []
    return [(_normalize(heard), _normalize(line.say))]


def _closest(heard: list[str], meant: list[str]) -> tuple[str, str, float]:
    """The pieces of the two that are most alike: "sogiorno grazie" heard for
    "soggiorno" is "sogiorno" for "soggiorno", the thanks are not part of it."""
    best = ("", "", 0.0)
    for a in _pieces(heard):
        for b in _pieces(meant):
            alike = SequenceMatcher(a=a, b=b).ratio()
            if alike > best[2]:
                best = (a, b, alike)
    return best


def _pieces(words: list[str]) -> list[str]:
    return [" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, len(words) + 1)]


class WarmUp:
    def __init__(
        self,
        lines: Iterable[Line],
        memory: HouseMemory,
        language: Language,
        prompts: Prompts,
        *,
        clock: Callable[[], float] = time.monotonic,
        duration: float = DURATION,
    ) -> None:
        self.lines = list(lines)
        self._memory = memory
        self._language = language
        self._prompts = prompts
        self._clock = clock
        self._until = clock() + duration
        self.heard: list[Heard] = []
        self.stopped = False
        # Who is doing the warm-up (HA user, device): the first to speak.
        # Anybody else in the house is answered as usual meanwhile.
        self.speaker: tuple[str | None, str | None] | None = None

    @property
    def active(self) -> bool:
        return (
            not self.stopped and len(self.heard) < len(self.lines) and self._clock() < self._until
        )

    def takes(self, speaker: tuple[str | None, str | None]) -> bool:
        """Whether this sentence is for the warm-up: the first speaker's are."""
        if not self.active:
            return False
        if self.speaker is None:
            self.speaker = speaker
        return self.speaker == speaker

    def reply(self, text: str) -> tuple[str, bool]:
        """What to answer to a sentence heard during the warm-up, and whether to listen again."""
        line = self.lines[len(self.heard)]
        learned = learned_from(line, text, self._language)
        kind = "name" if line.kind == "name" else "answer"
        for heard, meant in learned:
            self._memory.confirm(kind, heard, meant, source="warm_up")
        self.heard.append(Heard(line.say, text, tuple(learned)))
        if len(self.heard) == len(self.lines):
            return self._prompts.done, False
        return self._prompts.next.format(line=self.lines[len(self.heard)].say), True

    def stop(self) -> None:
        self.stopped = True

    def progress(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "lines": [{"say": line.say, "kind": line.kind} for line in self.lines],
            "heard": [
                {"say": h.say, "heard": h.heard, "learned": [list(pair) for pair in h.learned]}
                for h in self.heard
            ],
        }


@dataclass
class WarmUps:
    """The warm-up of a `bartimaeus serve`, if one is on (at most one at a time)."""

    memory: HouseMemory | None
    current: WarmUp | None = field(default=None)


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    letters = "".join(c if c.isalnum() else " " for c in decomposed if not unicodedata.combining(c))
    return " ".join(letters.split())


def _words(text: str) -> list[str]:
    return _normalize(text).split()
