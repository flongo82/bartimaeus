from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog, build_catalog, diff_catalogs
from tests.conftest import raw_from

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


# --- Visibilità ---------------------------------------------------------------


def test_assist_exposure_keeps_only_entities_exposed_to_assist(catalog: Catalog) -> None:
    # La serratura non è esposta; la TV è esposta solo a Google Assistant.
    assert set(catalog.entities) == ASSIST_ENTITIES


def test_all_exposure_hides_what_home_assistant_hides(casa: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(casa, exposure="all"))
    assert set(catalog.entities) == ASSIST_ENTITIES | {
        "lock.porta_ingresso",
        "media_player.tv_soggiorno",
        "input_boolean.modalita_ospiti",  # senza voce nel registro
    }
    # Esclusi: nascosta, di diagnostica, disabilitata.
    assert "switch.helper_nascosto" not in catalog.entities
    assert "sensor.tapparella_soggiorno_segnale_wifi" not in catalog.entities
    assert "light.vecchia_lampada" not in catalog.entities


# --- Dati delle entità ----------------------------------------------------------


def test_area_comes_from_device_unless_entity_overrides_it(catalog: Catalog) -> None:
    assert catalog.entities["light.plafoniera_soggiorno"].area_id == "soggiorno"
    # Dispositivo in cameretta, ma l'entità è stata spostata in camera.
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
    # Solo apri/chiudi: niente posizione, niente stop.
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


# --- Stanze e ricerca ---------------------------------------------------------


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
    assert catalog.resolve_area(text) == expected


def test_search_plural_finds_shutters_but_not_the_garage_door(catalog: Catalog) -> None:
    assert ids(catalog.search("tutte le tapparelle")) == {
        "cover.tapparella_soggiorno",
        "cover.tapparella_cucina",
        "cover.tapparella_camera",
        "cover.tapparella_cameretta",
    }


def test_search_returns_only_the_best_matches(catalog: Catalog) -> None:
    assert ids(catalog.search("tapparelle soggiorno")) == {"cover.tapparella_soggiorno"}
    assert ids(catalog.search("persiana salotto")) == {"cover.tapparella_soggiorno"}


def test_search_by_alias(catalog: Catalog) -> None:
    assert ids(catalog.search("luce grande")) == {"light.plafoniera_soggiorno"}


def test_search_with_area_and_domain_filters(catalog: Catalog) -> None:
    assert ids(catalog.search("luci", area="primo piano")) == {"light.comodino"}
    assert ids(catalog.search(domain="light")) == {
        "light.plafoniera_soggiorno",
        "light.cucina",
        "light.comodino",
    }
    assert catalog.search("luci", area="cantina") == []


def test_search_garage_matches_area_and_vocabulary(catalog: Catalog) -> None:
    assert ids(catalog.search("garage")) == {"cover.basculante_garage", "switch.presa_caldaia"}
    assert ids(catalog.search("basculante")) == {"cover.basculante_garage"}


def test_search_without_matches(catalog: Catalog) -> None:
    assert catalog.search("frigorifero") == []


# --- Rappresentazione per il prompt --------------------------------------------


def test_render_compact_groups_by_floor_and_area(catalog: Catalog) -> None:
    text = catalog.render_compact()
    headings = [line for line in text.splitlines() if line.startswith("#")]
    assert headings == [
        "# Piano terra",
        "## Cucina",
        "## Soggiorno (alias: salotto)",
        "# Primo piano (alias: sopra, piano di sopra)",
        "## Camera matrimoniale (alias: camera da letto)",
        "## Cameretta",
        "# Senza piano",
        "## Garage",
        "## Senza stanza",
    ]
    assert (
        "- cover.tapparella_cameretta | Tapparella cameretta | tipo: shutter "
        "| azioni: close_cover, open_cover"
    ) in text
    assert (
        "- light.plafoniera_soggiorno | Plafoniera soggiorno | alias: luce grande "
        "| azioni: toggle, turn_off, turn_on"
    ) in text


def test_render_states(casa: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(casa, exposure="all"))
    lines = catalog.render_states().splitlines()
    assert lines[:2] == [
        "- climate.termostato: heat "
        "(temperatura impostata 21, misurata 20.5, modalità possibili off/heat)",
        "- cover.basculante_garage: closed",
    ]
    assert "- cover.tapparella_cucina: open (posizione 80%)" in lines
    assert "- light.plafoniera_soggiorno: on (luminosità 71%)" in lines
    assert "- light.cucina: off" in lines  # spenta: la luminosità non conta
    assert "- sensor.temperatura_soggiorno: 20.5 °C" in lines
    assert "- lock.porta_ingresso: locked" in lines
    # Le scene no: il loro stato è solo l'ora dell'ultima attivazione.
    assert not any("scene." in line for line in lines)
    assert catalog.render_states(["light.cucina", "light.inesistente"]) == "- light.cucina: off"


def test_render_service_fields(casa: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(casa, exposure="all"))
    lines = catalog.render_service_fields().splitlines()
    assert "- cover.set_cover_position: position (obbligatorio, numero 0–100 %)" in lines
    assert (
        "- climate.set_temperature: temperature (numero 0–250), "
        "hvac_mode (uno tra i valori di hvac_modes dell'entità)"
    ) in lines
    # I campi dentro le sezioni (advanced_fields) ci sono anche loro.
    assert (
        "- light.turn_on: brightness_pct (numero 0–100 %), transition (numero 0–300 seconds)"
        in lines
    )
    assert "- lock.unlock: code (testo)" in lines
    # Le azioni senza parametri, o di servizi che nessuna entità usa, no.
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
    assert not catalog.update_state("light.inesistente", {"state": "on"})


# --- Differenze -----------------------------------------------------------------


def test_diff_catalogs(casa: dict[str, Any]) -> None:
    old = build_catalog(raw_from(casa))

    casa["entity_registry"].append(
        {
            "entity_id": "light.bagno",
            "device_id": None,
            "area_id": "bagno",
            "disabled_by": None,
            "hidden_by": None,
            "entity_category": None,
        }
    )
    casa["states"].append(
        {"entity_id": "light.bagno", "state": "off", "attributes": {"friendly_name": "Luce bagno"}}
    )
    casa["exposed"]["light.bagno"] = {"conversation": True}
    del casa["exposed"]["switch.presa_caldaia"]
    casa["entity_details"]["light.cucina"] = {"aliases": ["luce dei fornelli"]}
    new = build_catalog(raw_from(casa))

    diff = diff_catalogs(old, new)
    assert diff.added == ("light.bagno",)
    assert diff.removed == ("switch.presa_caldaia",)
    assert diff.changed == ("light.cucina",)
    assert not diff_catalogs(new, new)
