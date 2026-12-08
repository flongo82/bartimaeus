"""Lo script che trasforma l'HA di prova nella casa dei test (sviluppo/ha-prova/prepara.py)."""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "sviluppo" / "ha-prova" / "prepara.py"


@pytest.fixture(scope="module")
def prepara() -> ModuleType:
    spec = importlib.util.spec_from_file_location("prepara", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_demo_source_has_a_place_in_the_test_house(
    prepara: ModuleType, casa: dict[str, Any]
) -> None:
    # Se la casa dei test cambia un identificativo, lo script va aggiornato.
    house_ids = {e["entity_id"] for e in casa["entity_registry"]}
    assert set(prepara.DEMO) <= house_ids
    assert len(set(prepara.DEMO.values())) == len(prepara.DEMO)


def test_wanted_entities_follow_the_test_house(prepara: ModuleType, casa: dict[str, Any]) -> None:
    wanted = prepara.wanted_entities(casa)

    plafoniera = wanted["light.plafoniera_soggiorno"]
    assert plafoniera["name"] == "Plafoniera soggiorno"
    assert plafoniera["aliases"] == [None, "luce grande"]  # None: il nome dell'entità
    assert wanted["cover.tapparella_soggiorno"]["aliases"] == ["persiana del salotto"]
    assert wanted["cover.tapparella_cucina"]["aliases"] == [None]  # solo il nome
    assert plafoniera["area_id"] == "soggiorno"  # dal dispositivo
    assert wanted["cover.tapparella_cucina"]["device_class"] == "shutter"  # dallo stato
    assert wanted["cover.basculante_garage"]["device_class"] == "garage"
    assert wanted["switch.helper_nascosto"]["hidden_by"] == "user"
    assert "sensor.tapparella_soggiorno_segnale_wifi" not in wanted  # diagnostica


def test_exposed_entities_are_those_of_assist(prepara: ModuleType, casa: dict[str, Any]) -> None:
    exposed = prepara.exposed_entities(casa)
    assert len(exposed) == 13
    assert "media_player.tv_soggiorno" not in exposed  # esposta solo a Google
    assert "lock.porta_ingresso" not in exposed


def test_initial_calls_restore_the_documented_state(
    prepara: ModuleType, casa: dict[str, Any]
) -> None:
    calls = {(e, f"{d}.{s}"): data for e, d, s, data in prepara.initial_calls(casa)}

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
    # Sensori e scene non si comandano.
    assert not {e for e, _ in calls if e.startswith(("sensor.", "scene."))}


@pytest.mark.parametrize(
    "url",
    ["http://homeassistant.local:8123", "http://192.168.1.10:8123", "https://casa.example.org"],
)
def test_refuses_a_real_house(prepara: ModuleType, url: str) -> None:
    with pytest.raises(prepara.PrepareError, match="solo sull'HA di prova"):
        prepara.check_local(url)


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8123", "http://localhost:8123", "http://[::1]:8123"]
)
def test_accepts_this_computer(prepara: ModuleType, url: str) -> None:
    prepara.check_local(url)
