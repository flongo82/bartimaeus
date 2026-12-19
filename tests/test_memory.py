"""The house memory: corrections learned from use, trusted at two confirmations."""

import json
from pathlib import Path

import pytest

from bartimaeus import memory
from bartimaeus.memory import HouseMemory


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_correction_is_trusted_at_the_second_confirmation(tmp_path: Path) -> None:
    house = HouseMemory(tmp_path / "memory.json")

    first = house.confirm("name", "seranda", "serranda")
    assert first is not None and not first.trusted
    assert house.trusted("name") == {}

    house.confirm("name", "Seranda", "Serranda")
    assert house.trusted("name") == {"seranda": "serranda"}
    # Another kind knows nothing of it.
    assert house.trusted("answer") == {}


def test_the_guided_tests_are_trusted_at_once(tmp_path: Path) -> None:
    house = HouseMemory(tmp_path / "memory.json")
    house.confirm("answer", "c", "sì", source="warm_up")
    assert house.trusted("answer") == {"c": "sì"}


def test_a_no_forgets_it(tmp_path: Path) -> None:
    house = HouseMemory(tmp_path / "memory.json")
    house.confirm("name", "seranda", "serranda")
    house.confirm("name", "seranda", "serranda")

    assert house.deny("name", "seranda", "serranda")
    assert house.trusted("name") == {}
    assert not house.deny("name", "seranda", "serranda")


def test_nothing_to_learn_from_the_same_words(tmp_path: Path) -> None:
    house = HouseMemory(tmp_path / "memory.json")
    assert house.confirm("name", "serranda", "Serranda") is None
    assert house.confirm("name", " ", "serranda") is None
    assert len(house) == 0


def test_it_is_kept_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "state" / "memory.json"
    house = HouseMemory(path)
    house.confirm("name", "seranda", "serranda")
    house.confirm("name", "seranda", "serranda")

    again = HouseMemory(path)
    assert again.trusted("name") == {"seranda": "serranda"}
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == memory.VERSION
    # Written whole and renamed: no temporary file left behind.
    assert sorted(p.name for p in path.parent.iterdir()) == ["memory.json"]


def test_without_a_file_it_only_lives_in_memory() -> None:
    house = HouseMemory(None)
    house.confirm("name", "seranda", "serranda")
    assert len(house) == 1


@pytest.mark.parametrize(
    "content",
    ["not json", '{"version": 99, "corrections": []}', '{"version": 1, "corrections": [{}]}'],
)
def test_an_unreadable_file_is_set_aside(tmp_path: Path, content: str) -> None:
    path = tmp_path / "memory.json"
    path.write_text(content, encoding="utf-8")

    house = HouseMemory(path)

    assert len(house) == 0
    assert (tmp_path / "memory.json.corrupt").read_text(encoding="utf-8") == content


def test_the_more_confirmed_meaning_wins(tmp_path: Path) -> None:
    house = HouseMemory(tmp_path / "memory.json")
    for _ in range(3):
        house.confirm("name", "salone", "salotto")
    for _ in range(2):
        house.confirm("name", "salone", "sala")
    assert house.trusted("name") == {"salone": "salotto"}


def test_past_the_maximum_the_oldest_go(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory, "MAX_ENTRIES", 2)
    clock = Clock()
    house = HouseMemory(tmp_path / "memory.json", clock=clock)
    for word in ("uno", "due", "tre"):
        clock.now += 1
        house.confirm("name", word, "x")

    assert [entry.heard for entry in house.entries()] == ["due", "tre"]
