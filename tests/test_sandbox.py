"""The script that turns the sandbox HA into the sample house (dev/sandbox/prepare.py)."""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "dev" / "sandbox" / "prepare.py"


@pytest.fixture(scope="module")
def prepare() -> ModuleType:
    spec = importlib.util.spec_from_file_location("prepare", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_demo_source_has_a_place_in_the_sample_house(
    prepare: ModuleType, house: dict[str, Any]
) -> None:
    # If the sample house changes an identifier, the script must be updated.
    house_ids = {e["entity_id"] for e in house["entity_registry"]}
    assert set(prepare.DEMO) <= house_ids
    assert len(set(prepare.DEMO.values())) == len(prepare.DEMO)


def test_wanted_entities_follow_the_sample_house(
    prepare: ModuleType, house: dict[str, Any]
) -> None:
    wanted = prepare.wanted_entities(house)

    plafoniera = wanted["light.plafoniera_soggiorno"]
    assert plafoniera["name"] == "Plafoniera soggiorno"
    assert plafoniera["aliases"] == [None, "luce grande"]  # None: the entity's name
    assert wanted["cover.tapparella_soggiorno"]["aliases"] == ["persiana del salotto"]
    assert wanted["cover.tapparella_cucina"]["aliases"] == [None]  # the name only
    assert plafoniera["area_id"] == "soggiorno"  # from the device
    assert wanted["cover.tapparella_cucina"]["device_class"] == "shutter"  # from the state
    assert wanted["cover.basculante_garage"]["device_class"] == "garage"
    assert wanted["switch.helper_nascosto"]["hidden_by"] == "user"
    assert "sensor.tapparella_soggiorno_segnale_wifi" not in wanted  # diagnostic


def test_exposed_entities_are_those_of_assist(prepare: ModuleType, house: dict[str, Any]) -> None:
    exposed = prepare.exposed_entities(house)
    assert len(exposed) == 13
    assert "media_player.tv_soggiorno" not in exposed  # exposed to Google only
    assert "lock.porta_ingresso" not in exposed


def test_initial_calls_restore_the_documented_state(
    prepare: ModuleType, house: dict[str, Any]
) -> None:
    calls = {(e, f"{d}.{s}"): data for e, d, s, data in prepare.initial_calls(house)}

    assert calls[("light.plafoniera_soggiorno", "light.turn_on")] == {"brightness": 180}
    assert ("light.cucina", "light.turn_off") in calls
    assert calls[("cover.tapparella_cucina", "cover.set_cover_position")] == {"position": 80}
    assert calls[("cover.tapparella_camera", "cover.set_cover_position")] == {"position": 0}
    assert ("cover.tapparella_cameretta", "cover.open_cover") in calls
    assert ("cover.basculante_garage", "cover.close_cover") in calls
    assert ("lock.porta_ingresso", "lock.lock") in calls
    assert calls[("climate.termostato", "climate.set_hvac_mode")] == {"hvac_mode": "heat"}
    assert calls[("climate.termostato", "climate.set_temperature")] == {"temperature": 21}
    assert ("switch.presa_caldaia", "switch.turn_on") in calls
    assert ("media_player.tv_soggiorno", "media_player.turn_off") in calls
    # Sensors and scenes are not controlled.
    assert not {e for e, _ in calls if e.startswith(("sensor.", "scene."))}


@pytest.mark.parametrize(
    "url",
    ["http://homeassistant.local:8123", "http://192.168.1.10:8123", "https://casa.example.org"],
)
def test_refuses_a_real_house(prepare: ModuleType, url: str) -> None:
    with pytest.raises(prepare.PrepareError, match="only works on the sandbox HA"):
        prepare.check_local(url)


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8123", "http://localhost:8123", "http://[::1]:8123"]
)
def test_accepts_this_computer(prepare: ModuleType, url: str) -> None:
    prepare.check_local(url)


@pytest.mark.parametrize("language", ["it", "it-IT", "IT"])
def test_no_note_when_ha_speaks_the_sample_house_language(
    prepare: ModuleType, house: dict[str, Any], language: str
) -> None:
    assert house["language"] == "it"
    assert prepare.language_note(language, house) is None


@pytest.mark.parametrize("language", ["en", "en-GB", None])
def test_note_when_ha_speaks_another_language(
    prepare: ModuleType, house: dict[str, Any], language: str | None
) -> None:
    note = prepare.language_note(language, house)
    assert note is not None
    assert "BARTIMAEUS_LANGUAGE=it" in note
