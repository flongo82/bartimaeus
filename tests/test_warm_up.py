"""The guided warm-up: what is learned from a sentence, and how serve runs it."""

from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bartimaeus.ha.catalog import Catalog
from bartimaeus.languages import get_language
from bartimaeus.memory import HouseMemory
from bartimaeus.server import WARM_UP_PATH, Service, Utterance, make_app
from bartimaeus.warm_up import (
    Line,
    Prompts,
    WarmUp,
    WarmUpError,
    choose_names,
    learned_from,
    lines_from_json,
)
from tests.test_dialog import Clock
from tests.test_server import AUTH, SECRET, Harness

IT = get_language("it")
PROMPTS = Prompts(next="Ora di': {line}", done="Finito.")


@pytest.mark.parametrize(
    ("say", "heard", "learned"),
    [
        ("Tapparella cucina", "Tapparella cucina.", []),
        ("Tapparella cucina", "Tapparela cucina", [("tapparela", "tapparella")]),
        ("Luce soggiorno", "Luce sogiorno, grazie", [("sogiorno", "soggiorno")]),
        ("Luce del soggiorno", "Luce sogiorno", [("sogiorno", "soggiorno")]),
        # Two words heard for one.
        ("Serranda garage", "Serra nda garage", [("serra nda", "serranda")]),
        # Something else entirely: nothing to learn.
        ("Tapparella cucina", "Ciao come stai", []),
        # A short word: maybe the plural, not a mistake.
        ("Luce cucina", "Luci cucina", []),
        ("Tapparella cucina", "", []),
    ],
)
def test_what_a_name_teaches(say: str, heard: str, learned: list[tuple[str, str]]) -> None:
    assert learned_from(Line(say, "name"), heard, IT) == learned


@pytest.mark.parametrize(
    ("line", "heard", "learned"),
    [
        (Line("Sì", "yes"), "Sì.", []),
        (Line("Sì", "yes"), "Zì.", [("zi", "si")]),
        (Line("No", "no"), "Nò", []),
        (Line("Annulla", "no"), "A zero", [("a zero", "annulla")]),
        # A sentence is not a misheard yes.
        (Line("Sì", "yes"), "Che tempo fa domani", []),
        # A no heard for a yes is not learned as a yes.
        (Line("Sì", "yes"), "No", [("no", "si")]),
    ],
)
def test_what_a_yes_or_no_teaches(line: Line, heard: str, learned: list[tuple[str, str]]) -> None:
    assert learned_from(line, heard, IT) == learned


def test_the_names_bring_the_most_words(catalog: Catalog) -> None:
    names = choose_names(catalog, limit=4)
    assert 0 < len(names) <= 4
    assert len(set(names)) == len(names)
    words = [set(n.lower().split()) for n in names]
    # Each one brings at least one word the ones before did not have.
    for i in range(1, len(words)):
        assert words[i] - set().union(*words[:i])


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        [{"say": "x", "kind": "maybe"}],
        [{"say": "", "kind": "name"}],
        [{"say": "x" * 101, "kind": "name"}],
        [{"say": "x", "kind": "name"}] * 13,
        ["x"],
    ],
)
def test_a_warm_up_must_say_what_to_say(data: Any) -> None:
    with pytest.raises(WarmUpError):
        lines_from_json(data)


def test_a_warm_up_learns_and_moves_on(tmp_path: Path) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    clock = Clock()
    warm_up = WarmUp(
        [Line("Tapparella cucina", "name"), Line("Sì", "yes")], memory, IT, PROMPTS, clock=clock
    )
    assert warm_up.reply("Tapparela cucina") == ("Ora di': Sì", True)
    assert warm_up.reply("Zì.") == ("Finito.", False)
    assert not warm_up.active
    # From the warm-up: trusted at once.
    assert memory.trusted("name") == {"tapparela": "tapparella"}
    assert memory.trusted("answer") == {"zi": "si"}
    assert warm_up.progress()["heard"][0] == {
        "say": "Tapparella cucina",
        "heard": "Tapparela cucina",
        "learned": [["tapparela", "tapparella"]],
    }


def test_a_warm_up_ends_by_itself(tmp_path: Path) -> None:
    clock = Clock()
    warm_up = WarmUp([Line("Sì", "yes")], HouseMemory(None), IT, PROMPTS, clock=clock, duration=60)
    assert warm_up.active
    clock.now += 61
    assert not warm_up.active


async def test_during_a_warm_up_nothing_is_executed(catalog: Catalog, tmp_path: Path) -> None:
    harness = Harness(catalog)
    memory = HouseMemory(tmp_path / "memory.json")
    harness.service = Service(
        harness._brain_for, harness.policy, IT, dry_run=False, clock=harness.clock, memory=memory
    )
    harness.service.start_warm_up(
        [{"say": "Luce cucina", "kind": "name"}, {"say": "Sì", "kind": "yes"}]
    )
    reply = await harness.service.reply(Utterance("Luce cugina", conversation_id="c1"))
    assert reply["speech"] == "Grazie. Ora di': Sì"
    assert reply["continue_conversation"] is True
    reply = await harness.service.reply(Utterance("Sì", conversation_id="c1"))
    assert reply["speech"] == "Grazie, le prove sono finite."
    assert reply["continue_conversation"] is False
    # The agent heard nothing, so nothing could run.
    assert harness.agents == {}
    assert memory.trusted("name") == {"cugina": "cucina"}


async def test_the_warm_up_is_for_whoever_starts_it(catalog: Catalog, tmp_path: Path) -> None:
    harness = Harness(catalog, *[])
    harness.service = Service(
        harness._brain_for,
        harness.policy,
        IT,
        dry_run=False,
        clock=harness.clock,
        memory=HouseMemory(tmp_path / "memory.json"),
    )
    harness.service.start_warm_up([{"say": "Luce cucina", "kind": "name"}])
    await harness.service.reply(Utterance("Luce cugina", conversation_id="c1", device_id="phone"))
    # The warm-up is over for the phone; and someone else was never part of it.
    warm_up = harness.service.warm_ups.current
    assert warm_up is not None and not warm_up.takes((None, "kitchen"))


async def test_the_warm_up_over_http(catalog: Catalog, tmp_path: Path) -> None:
    harness = Harness(catalog)
    harness.service = Service(
        harness._brain_for,
        harness.policy,
        IT,
        dry_run=False,
        clock=harness.clock,
        memory=HouseMemory(tmp_path / "memory.json"),
    )
    async with TestClient(TestServer(make_app(harness.service, SECRET))) as client:
        assert (await client.get(WARM_UP_PATH)).status == 401
        idle = await (await client.get(WARM_UP_PATH, headers=AUTH)).json()
        assert idle == {"active": False, "lines": [], "heard": []}
        bad = await client.post(WARM_UP_PATH, json={"lines": []}, headers=AUTH)
        assert bad.status == 400
        started = await client.post(
            WARM_UP_PATH, json={"lines": [{"say": "Sì", "kind": "yes"}]}, headers=AUTH
        )
        assert (await started.json())["active"] is True
        stopped = await (await client.delete(WARM_UP_PATH, headers=AUTH)).json()
        assert stopped["active"] is False


async def test_no_warm_up_without_a_house_memory(catalog: Catalog) -> None:
    with pytest.raises(WarmUpError, match="sample house"):
        Harness(catalog).service.start_warm_up([{"say": "Sì", "kind": "yes"}])
