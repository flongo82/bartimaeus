"""Commands made from a house's names, tried on its fast lane: `bartimaeus lane`.

The eval set is written for the sample house. This works on any house: for
each device people call by name (lights, switches, fans, covers) it makes the
commands to turn it on and off, or open and close it, with the language's
`command_phrases`: by its name and by each alias, and with the name heard
wrong as speech recognition does, a double letter lost ("seranda"), a word
split in two ("tappa rella"), a hard sound softened ("dapparella").

Each goes to the fast lane, so to Home Assistant's recognizer, which runs
nothing: nothing is executed and Claude is not called, so it costs nothing.
The house memory is left out: this measures the lane itself. It tells, for
each kind of sentence, how many the lane took right, took wrong, and left
to the agent, and why.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from bartimaeus.execution import is_delicate
from bartimaeus.fast_lane import FastLane
from bartimaeus.ha.catalog import Catalog
from bartimaeus.languages import Language
from bartimaeus.plan import Action

# The kinds of sentence, in the order they are shown.
KINDS = ("name", "alias", "double letter lost", "word split", "hard sound softened")
# Domain -> (command, service) pairs the fast lane handles by name.
_COMMANDS = {
    "light": (("turn_on", "turn_on"), ("turn_off", "turn_off")),
    "switch": (("turn_on", "turn_on"), ("turn_off", "turn_off")),
    "fan": (("turn_on", "turn_on"), ("turn_off", "turn_off")),
    "cover": (("open", "open_cover"), ("close", "close_cover")),
}
_VOWELS = frozenset("aeiou")
_SOFTER = {"t": "d", "p": "b", "c": "g", "k": "g"}
# A word is split only if it is at least this long.
MIN_SPLIT = 6
# How many of the commonest reasons to show.
TOP = 5


@dataclass(frozen=True)
class Command:
    kind: str
    sentence: str
    expected: Action


@dataclass
class Tally:
    right: int = 0
    wrong: list[tuple[Command, tuple[Action, ...]]] = field(default_factory=list)
    left: Counter[str] = field(default_factory=Counter)

    @property
    def total(self) -> int:
        return self.right + len(self.wrong) + sum(self.left.values())


@dataclass
class LaneResults:
    devices: int = 0
    # Devices the lane never takes (locks, gates...): not tried.
    sensitive: int = 0
    tallies: dict[str, Tally] = field(default_factory=lambda: {kind: Tally() for kind in KINDS})


def house_commands(
    catalog: Catalog, language: Language, *, misheard: bool = True
) -> tuple[list[Command], int]:
    """The commands for the house's devices, and how many sensitive ones were left out."""
    commands: list[Command] = []
    sensitive = 0
    for entity in sorted(catalog.entities.values(), key=lambda e: e.entity_id):
        pairs = _COMMANDS.get(entity.domain)
        if pairs is None:
            continue
        if is_delicate(entity):
            sensitive += 1
            continue
        for command, service in pairs:
            phrase = language.command_phrases.get(command)
            if phrase is None:
                continue
            expected = Action(entity.domain, service, (entity.entity_id,))
            names = [("name", entity.name), *(("alias", alias) for alias in entity.aliases)]
            for kind, name in names:
                commands.append(Command(kind, phrase.format(name=name), expected))
            if misheard:
                for kind, name in misheard_versions(entity.name):
                    commands.append(Command(kind, phrase.format(name=name), expected))
    return commands, sensitive


def misheard_versions(name: str) -> list[tuple[str, str]]:
    """The name as speech recognition might write it, one mistake at a time,
    in its longest word: (kind, name)."""
    words = name.split()
    if not words:
        return []
    at = max(range(len(words)), key=lambda i: len(words[i]))
    word = words[at]
    versions = []
    if double := re.search(r"([^\W\d_])\1", word):
        versions.append(("double letter lost", word[: double.start()] + word[double.start() + 1 :]))
    if len(word) >= MIN_SPLIT:
        middle = len(word) // 2
        cuts = [i for i in range(2, len(word) - 2) if word[i - 1].lower() in _VOWELS]
        if cuts:
            cut = min(cuts, key=lambda i: abs(i - middle))
            versions.append(("word split", f"{word[:cut]} {word[cut:]}"))
    for i, letter in enumerate(word):
        if letter.lower() in _SOFTER:
            softer = _SOFTER[letter.lower()]
            softer = softer.upper() if letter.isupper() else softer
            versions.append(("hard sound softened", word[:i] + softer + word[i + 1 :]))
            break
    return [(kind, " ".join([*words[:at], new, *words[at + 1 :]])) for kind, new in versions]


async def try_commands(
    lane: FastLane, catalog: Catalog, commands: Iterable[Command]
) -> LaneResults:
    results = LaneResults()
    for command in commands:
        tally = results.tallies[command.kind]
        found = await lane.propose(command.sentence, catalog)
        if found.plan is None:
            tally.left[found.reason.split(" (")[0] or "no reason"] += 1
        elif _same(found.plan.actions, (command.expected,)):
            tally.right += 1
        else:
            tally.wrong.append((command, found.plan.actions))
    return results


def _same(actual: Sequence[Action], expected: Sequence[Action]) -> bool:
    def key(action: Action) -> tuple[str, str, tuple[str, ...]]:
        return action.domain, action.service, tuple(sorted(action.entity_ids))

    return sorted(map(key, actual)) == sorted(map(key, expected))


def format_results(results: LaneResults) -> str:
    lines = [
        f"{'':<22}{'taken right':>12}{'taken wrong':>13}{'to the agent':>14}",
    ]
    for kind in KINDS:
        tally = results.tallies[kind]
        if not tally.total:
            continue
        lines.append(
            f"{kind:<22}{f'{tally.right}/{tally.total}':>12}{len(tally.wrong):>13}"
            f"{sum(tally.left.values()):>14}"
        )
    wrong = [item for kind in KINDS for item in results.tallies[kind].wrong]
    if wrong:
        lines += ["", "Taken wrong"]
        for command, actions in wrong:
            done = "; ".join(f"{a.domain}.{a.service} {', '.join(a.entity_ids)}" for a in actions)
            lines.append(f"  “{command.sentence}”: {done}, not {command.expected.entity_ids[0]}")
    left = [(kind, results.tallies[kind].left) for kind in KINDS if results.tallies[kind].left]
    if left:
        lines += ["", "Left to the agent, the commonest reasons"]
        for kind, reasons in left:
            said = ", ".join(f"{count} × {reason}" for reason, count in reasons.most_common(TOP))
            lines.append(f"  {kind}: {said}")
    return "\n".join(lines)
