"""The words speech recognition should expect: the house's own names.

Whisper takes a short text that conditions what it writes: told the names
of the house, it writes "Tapparella cucina" more often than "dapparella
cucina". It helps less than one would like (the house memory and the
warm-up do most of the work) but it costs nothing.

The text is short: Whisper cuts it at about 220 tokens, and a long one makes
it echo words nobody said. So the names go in the order people say them,
and the list stops at a budget:

1. the yes, no and cancel of the house's language, said at every confirmation;
2. the rooms, then the floors, where something is exposed to Assist;
3. the names and aliases of the devices people name out loud;
4. the other rooms and floors, then the other names.

Nothing is written by hand: another house, other words. The same text goes
to Bartimaeus (`Settings.speech_hints`): on a cough Whisper may write a
piece of it, and that is not something the user said (see
`dialog.is_hint_echo`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from bartimaeus.ha.catalog import Catalog
from bartimaeus.warm_up import SPOKEN_DOMAINS

# About 2 characters per token, as Whisper's server estimates: under 200 tokens.
MAX_CHARS = 400
# The devices people call by name: the warm-up's, and scenes and scripts,
# which have no other way to be called.
NAMED_DOMAINS = frozenset({*SPOKEN_DOMAINS, "scene", "script", "vacuum"})
# What would split a name into two hints, or cannot be said.
_SEPARATORS = re.compile(r"[,.;:!?\n\"\\]+")


def house_hints(
    catalog: Catalog, answers: Sequence[str] = (), *, max_chars: int = MAX_CHARS
) -> str:
    """The text for Whisper: the answers, then the house's names, within the budget."""
    used_areas = {
        area.area_id for entity in catalog.entities.values() if (area := catalog.area_of(entity))
    }
    used_floors = {
        area.floor_id for area in catalog.areas.values() if area.area_id in used_areas
    } - {None}

    def places(used: bool) -> list[str]:
        areas = [a for a in catalog.areas.values() if (a.area_id in used_areas) == used]
        floors = [f for f in catalog.floors.values() if (f.floor_id in used_floors) == used]
        return [text for place in (*areas, *floors) for text in (place.name, *place.aliases)]

    def names(spoken: bool) -> list[str]:
        entities = sorted(catalog.entities.values(), key=lambda e: e.name.lower())
        return [
            text
            for entity in entities
            if (entity.domain in NAMED_DOMAINS) == spoken
            for text in (entity.name, *entity.aliases)
        ]

    head = _clean(answers)
    rest = _clean([*places(True), *names(True), *places(False), *names(False)], skip=head)
    text = ""
    for group, ending in ((head, "."), (rest, "")):
        for index, item in enumerate(group):
            last = index == len(group) - 1
            piece = item + (ending if last else ",")
            candidate = f"{text} {piece}".strip()
            if len(candidate) > max_chars:
                return text.rstrip(",")
            text = candidate
    return text


def _clean(items: Iterable[str], skip: Iterable[str] = ()) -> list[str]:
    """Each name once (whatever its case), without what would split it."""
    seen = {item.lower() for item in skip}
    cleaned = []
    for item in items:
        text = " ".join(_SEPARATORS.sub(" ", item).split())
        if text and text.lower() not in seen:
            seen.add(text.lower())
            cleaned.append(text)
    return cleaned
