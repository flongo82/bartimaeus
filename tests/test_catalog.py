from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog, build_catalog, diff_catalogs
from bartimaeus.languages import get_language
from tests.conftest import raw_from

IT = get_language("it")
EN = get_language("en")

ASSIST_ENTITIES = {
    "light.plafoniera_soggiorno",
    "light.cucina",
    "light.comodino",
    "cover.tapparella_soggiorno",
    "cover.tapparella_cucina",
    "cover.tapparella_camera",
    "cover.tapparella_cameretta",
    "cover.basculante_garage",
    "climate.termostato",
    "sensor.temperatura_soggiorno",
    "switch.presa_caldaia",
    "scene.buonanotte",
    "scene.esco_di_casa",
}


def ids(entities: list[Any]) -> set[str]:
    return {e.entity_id for e in entities}


def actions(catalog: Catalog, entity_id: str) -> list[str]:
    return [s.service for s in catalog.actions_for(catalog.entities[entity_id])]


# --- Visibility -----------------------------------------------------------------


def test_assist_exposure_keeps_only_entities_exposed_to_assist(catalog: Catalog) -> None:
    # The lock is not exposed; the TV is exposed only to Google Assistant.
    assert set(catalog.entities) == ASSIST_ENTITIES


def test_all_exposure_hides_what_home_assistant_hides(house: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(house, exposure="all"))
    assert set(catalog.entities) == ASSIST_ENTITIES | {
        "lock.porta_ingresso",
        "media_player.tv_soggiorno",
        "input_boolean.modalita_ospiti",  # no registry entry
    }
    # Left out: hidden, diagnostic, disabled.
    assert "switch.helper_nascosto" not in catalog.entities
    assert "sensor.tapparella_soggiorno_segnale_wifi" not in catalog.entities
    assert "light.vecchia_lampada" not in catalog.entities


# --- Entity data ----------------------------------------------------------------


def test_area_comes_from_device_unless_entity_overrides_it(catalog: Catalog) -> None:
    assert catalog.entities["light.plafoniera_soggiorno"].area_id == "soggiorno"
    # The device is in the kids' room, but the entity was moved to the bedroom.
    assert catalog.entities["light.comodino"].area_id == "camera_matrimoniale"
    assert catalog.entities["light.cucina"].area_id == "cucina"


def test_aliases_skip_the_computed_name_placeholder(catalog: Catalog) -> None:
    assert catalog.entities["light.plafoniera_soggiorno"].aliases == ("luce grande",)


def test_device_class_and_features(catalog: Catalog) -> None:
    garage = catalog.entities["cover.basculante_garage"]
    assert garage.device_class == "garage"
    assert garage.supported_features == 3


def test_actions_follow_supported_features(catalog: Catalog) -> None:
    assert actions(catalog, "cover.tapparella_soggiorno") == [
        "close_cover",
        "open_cover",
        "set_cover_position",
        "stop_cover",
    ]
    # Only open/close: no position, no stop.
    assert actions(catalog, "cover.tapparella_cameretta") == ["close_cover", "open_cover"]
    assert actions(catalog, "climate.termostato") == [
        "set_hvac_mode",
        "set_temperature",
        "turn_off",
        "turn_on",
    ]
    assert actions(catalog, "sensor.temperatura_soggiorno") == []


def test_generic_services_of_other_domains_are_not_actions(catalog: Catalog) -> None:
    assert "turn_on" in actions(catalog, "light.cucina")
    assert all(s.domain == "light" for s in catalog.actions_for(catalog.entities["light.cucina"]))


def test_service_fields_are_flattened_out_of_sections(catalog: Catalog) -> None:
    fields = {f.name: f for f in catalog.services["light"]["turn_on"].fields}
    assert set(fields) == {"brightness_pct", "transition"}
    assert catalog.services["cover"]["set_cover_position"].fields[0].required


# --- Areas and search -----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Salotto", {"soggiorno"}),
        ("soggiorno", {"soggiorno"}),
        ("primo piano", {"camera_matrimoniale", "cameretta", "bagno"}),
        ("sopra", {"camera_matrimoniale", "cameretta", "bagno"}),
        ("camera", {"camera_matrimoniale"}),
        ("camere", {"camera_matrimoniale"}),
        ("cantina", set()),
    ],
)
def test_resolve_area(catalog: Catalog, text: str, expected: set[str]) -> None:
    assert catalog.resolve_area(text, IT) == expected


def test_search_plural_finds_shutters_but_not_the_garage_door(catalog: Catalog) -> None:
    assert ids(catalog.search("tutte le tapparelle", language=IT)) == {
        "cover.tapparella_soggiorno",
        "cover.tapparella_cucina",
        "cover.tapparella_camera",
        "cover.tapparella_cameretta",
    }


def test_search_returns_only_the_best_matches(catalog: Catalog) -> None:
    assert ids(catalog.search("tapparelle soggiorno", language=IT)) == {
        "cover.tapparella_soggiorno"
    }
    assert ids(catalog.search("persiana salotto", language=IT)) == {"cover.tapparella_soggiorno"}


def test_search_by_alias(catalog: Catalog) -> None:
    assert ids(catalog.search("luce grande", language=IT)) == {"light.plafoniera_soggiorno"}


def test_search_kind_words_come_from_the_language(catalog: Catalog) -> None:
    # "Lampada comodino" is found as a light ("luci") only through the Italian pack.
    assert ids(catalog.search("luci", area="primo piano", language=IT)) == {"light.comodino"}
    assert catalog.search("luci", area="primo piano") == []
    # The English pack knows the kinds too, whatever language the names are in.
    blinds = ids(catalog.search("blinds", language=EN))
    assert "cover.tapparella_cucina" in blinds
    assert "cover.basculante_garage" not in blinds
    assert ids(catalog.search("all the garage doors", language=EN)) == {"cover.basculante_garage"}


def test_search_with_area_and_domain_filters(catalog: Catalog) -> None:
    assert ids(catalog.search("luci", area="primo piano", language=IT)) == {"light.comodino"}
    assert ids(catalog.search(domain="light", language=IT)) == {
        "light.plafoniera_soggiorno",
        "light.cucina",
        "light.comodino",
    }
    assert catalog.search("luci", area="cantina", language=IT) == []


def test_search_garage_matches_area_and_vocabulary(catalog: Catalog) -> None:
    assert ids(catalog.search("garage", language=IT)) == {
        "cover.basculante_garage",
        "switch.presa_caldaia",
    }
    assert ids(catalog.search("basculante", language=IT)) == {"cover.basculante_garage"}


def test_search_without_matches(catalog: Catalog) -> None:
    assert catalog.search("frigorifero", language=IT) == []


# --- Rendering for the prompt ---------------------------------------------------


def test_render_compact_groups_by_floor_and_area(catalog: Catalog) -> None:
    text = catalog.render_compact()
    headings = [line for line in text.splitlines() if line.startswith("#")]
    assert headings == [
        "# Piano terra",
        "## Cucina",
        "## Soggiorno (aliases: salotto)",
        "# Primo piano (aliases: sopra, piano di sopra)",
        "## Camera matrimoniale (aliases: camera da letto)",
        "## Cameretta",
        "# No floor",
        "## Garage",
        "## No room",
    ]
    assert (
        "- cover.tapparella_cameretta | Tapparella cameretta | type: shutter "
        "| actions: close_cover, open_cover"
    ) in text
    assert (
        "- light.plafoniera_soggiorno | Plafoniera soggiorno | aliases: luce grande "
        "| actions: toggle, turn_off, turn_on"
    ) in text


def test_render_states(house: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(house, exposure="all"))
    lines = catalog.render_states().splitlines()
    assert lines[:2] == [
        "- climate.termostato: heat (set to 21, measured 20.5, possible modes off/heat)",
        "- cover.basculante_garage: closed",
    ]
    assert "- cover.tapparella_cucina: open (position 80%)" in lines
    assert "- light.plafoniera_soggiorno: on (brightness 71%)" in lines
    assert "- light.cucina: off" in lines  # off: the brightness does not count
    assert "- sensor.temperatura_soggiorno: 20.5 °C" in lines
    assert "- lock.porta_ingresso: locked" in lines
    # Not the scenes: their state is only the time they were last activated.
    assert not any("scene." in line for line in lines)
    assert catalog.render_states(["light.cucina", "light.nonexistent"]) == "- light.cucina: off"


def test_render_service_fields(house: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(house, exposure="all"))
    lines = catalog.render_service_fields().splitlines()
    assert "- cover.set_cover_position: position (required, number 0–100 %)" in lines
    assert (
        "- climate.set_temperature: temperature (number 0–250), "
        "hvac_mode (one of the entity's hvac_modes values)"
    ) in lines
    # The fields inside sections (advanced_fields) are there too.
    assert (
        "- light.turn_on: brightness_pct (number 0–100 %), transition (number 0–300 seconds)"
        in lines
    )
    assert "- lock.unlock: code (text)" in lines
    # Not the actions without parameters, nor services that no entity uses.
    assert not any(line.startswith(("- cover.close_cover", "- homeassistant.")) for line in lines)


def test_render_states_clips_long_text_and_skips_missing_values(catalog: Catalog) -> None:
    sensor = catalog.entities["sensor.temperatura_soggiorno"]
    catalog.entities[sensor.entity_id] = replace(sensor, state="x" * 200)
    cover = catalog.entities["cover.tapparella_cucina"]
    catalog.entities[cover.entity_id] = replace(cover, state="unavailable")

    states = catalog.render_states([sensor.entity_id, cover.entity_id]).splitlines()

    assert states[0] == "- cover.tapparella_cucina: unavailable"
    assert states[1] == f"- sensor.temperatura_soggiorno: {'x' * 79}… °C"


def test_render_compact_ignores_states(catalog: Catalog) -> None:
    before = catalog.render_compact()
    catalog.update_state(
        "cover.tapparella_soggiorno",
        {"state": "closed", "attributes": {"friendly_name": "Tapparella soggiorno"}},
    )
    assert catalog.render_compact() == before
    assert "20.5" not in before


def test_update_state(catalog: Catalog) -> None:
    assert catalog.update_state("light.cucina", {"state": "on", "attributes": {}})
    assert catalog.entities["light.cucina"].state == "on"
    assert catalog.entities["light.cucina"].name == "Luce cucina"
    assert not catalog.update_state("light.nonexistent", {"state": "on"})


# --- Differences ----------------------------------------------------------------


def test_diff_catalogs(house: dict[str, Any]) -> None:
    old = build_catalog(raw_from(house))

    house["entity_registry"].append(
        {
            "entity_id": "light.bagno",
            "device_id": None,
            "area_id": "bagno",
            "disabled_by": None,
            "hidden_by": None,
            "entity_category": None,
        }
    )
    house["states"].append(
        {"entity_id": "light.bagno", "state": "off", "attributes": {"friendly_name": "Luce bagno"}}
    )
    house["exposed"]["light.bagno"] = {"conversation": True}
    del house["exposed"]["switch.presa_caldaia"]
    house["entity_details"]["light.cucina"] = {"aliases": ["luce dei fornelli"]}
    new = build_catalog(raw_from(house))

    diff = diff_catalogs(old, new)
    assert diff.added == ("light.bagno",)
    assert diff.removed == ("switch.presa_caldaia",)
    assert diff.changed == ("light.cucina",)
    assert not diff_catalogs(new, new)
