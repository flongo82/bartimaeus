"""`bartimaeus lane`: commands made from a house's names, tried on its fast lane."""

from __future__ import annotations

from typing import Any

from bartimaeus.fast_lane import FastLaneResult
from bartimaeus.ha.catalog import Catalog
from bartimaeus.lane_check import (
    Command,
    format_results,
    house_commands,
    misheard_versions,
    try_commands,
)
from bartimaeus.languages import get_language
from bartimaeus.plan import Action, Plan

IT = get_language("it")


def test_commands_from_the_names_of_the_house(catalog: Catalog) -> None:
    commands, sensitive = house_commands(catalog, IT)

    sentences = {c.sentence: c for c in commands}
    close = sentences["chiudi Tapparella soggiorno"]
    assert close.kind == "name"
    assert close.expected == Action("cover", "close_cover", ("cover.tapparella_soggiorno",))
    assert sentences["apri persiana del salotto"].kind == "alias"
    assert sentences["chiudi Taparella soggiorno"].kind == "double letter lost"
    assert sentences["accendi Luce cu cina"].kind == "word split"
    assert sentences["accendi Luce gucina"].kind == "hard sound softened"
    # The garage door is sensitive: the lane never takes it, so it is not tried.
    assert sensitive == 1
    assert not any("garage" in c.sentence.lower() for c in commands)
    # Sensors, thermostats and scenes are not commanded by name this way.
    assert {c.expected.domain for c in commands} <= {"light", "switch", "fan", "cover"}


def test_only_as_written() -> None:
    assert misheard_versions("") == []


def test_names_heard_wrong() -> None:
    assert misheard_versions("Tapparella soggiorno") == [
        ("double letter lost", "Taparella soggiorno"),
        ("word split", "Tappa rella soggiorno"),
        ("hard sound softened", "Dapparella soggiorno"),
    ]
    # Each mistake only where there is one to make.
    assert misheard_versions("Luce") == [("hard sound softened", "Luge")]


class FakeLane:
    def __init__(self, answers: dict[str, tuple[Action, ...] | str]) -> None:
        self.answers = answers

    async def propose(self, text: str, catalog: Any) -> FastLaneResult:
        answer = self.answers[text]
        if isinstance(answer, str):
            return FastLaneResult(None, reason=answer)
        return FastLaneResult(Plan(actions=answer, source="fast_lane"))


async def test_right_wrong_and_left(catalog: Catalog) -> None:
    lamp = Action("light", "turn_on", ("light.lamp",))
    other = Action("light", "turn_on", ("light.other",))
    commands = [
        Command("name", "accendi Lamp", lamp),
        Command("alias", "accendi lume", lamp),
        Command("word split", "accendi La mp", lamp),
        Command("hard sound softened", "accendi Lamb", lamp),
    ]
    lane = FakeLane(
        {
            "accendi Lamp": (lamp,),
            "accendi lume": (other,),
            "accendi La mp": "only partly recognized (name='La mp')",
            "accendi Lamb": "only partly recognized (name='Lamb')",
        }
    )

    results = await try_commands(lane, catalog, commands)  # type: ignore[arg-type]

    assert results.tallies["name"].right == 1
    assert results.tallies["alias"].wrong == [(commands[1], (other,))]
    text = format_results(results)
    assert "name                           1/1            0             0" in text
    assert "“accendi lume”: light.turn_on light.other, not light.lamp" in text
    assert "  word split: 1 × only partly recognized" in text
    assert "double letter lost" not in text
