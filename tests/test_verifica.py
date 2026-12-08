"""bartimaeus verifica: nomi, stanze e tipi dei dispositivi."""

from dataclasses import replace
from typing import Any

import pytest

from bartimaeus import verifica
from bartimaeus.ha.catalog import Area, Catalog, Entity, Floor
from bartimaeus.ha.client import HAClient
from bartimaeus.ha.loader import catalog_from_snapshot, load_catalog
from bartimaeus.policy import Risk, load_policy
from bartimaeus.verifica import Finding, Group

POLICY = load_policy()


def house(
    *entities: Entity, areas: tuple[Area, ...] = (), floors: tuple[Floor, ...] = ()
) -> Catalog:
    default_areas = (Area("cucina", "Cucina"), Area("bagno", "Bagno"), Area("garage", "Garage"))
    return Catalog(
        floors={f.floor_id: f for f in floors},
        areas={a.area_id: a for a in areas or default_areas},
        devices={},
        entities={e.entity_id: e for e in entities},
        services={},
    )


def entity(entity_id: str, name: str, area: str | None = "cucina", **fields: Any) -> Entity:
    return Entity(entity_id, name, area_id=area, **fields)


def findings(catalog: Catalog, group: Group | None = None, policy: Any = POLICY) -> list[Finding]:
    return [f for f in verifica.check(catalog, policy) if group is None or f.group is group]


def subjects(found: list[Finding]) -> list[str]:
    return [f.subject for f in found]


# --- Sicurezza ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("device", "what"),
    [
        (entity("switch.cancello", "Cancello", "garage"), "un cancello"),
        (entity("switch.rele_cancello", "Relè cancello pedonale", "garage"), "un cancello"),
        (entity("switch.gate", "Gate", "garage"), "un cancello"),
        (entity("switch.apri_portone", "Apri portone", "garage"), "un portone"),
        (entity("input_boolean.allarme", "Allarme notte"), "un allarme"),
        # Il nome dice poco, ma l'alias sì.
        (entity("switch.shelly_1", "Shelly 1", aliases=("apriporta",)), "una porta"),
    ],
)
def test_access_disguised_as_something_harmless(device: Entity, what: str) -> None:
    [finding] = findings(house(device), Group.SAFETY)

    assert what in finding.detail
    assert "per la policy è verde" in finding.detail
    assert finding.snippet == f'"{device.entity_id}" = "rosso"'


def test_heating_appliances_need_at_least_a_confirmation() -> None:
    stove = entity("switch.presa_stufa", "Presa stufa", "bagno")
    [finding] = findings(house(stove), Group.SAFETY)

    assert finding.detail == (
        "un apparecchio che scalda (stufa), ma per la policy è verde (dominio switch)"
    )
    assert finding.snippet == '"switch.presa_stufa" = "giallo"'


@pytest.mark.parametrize(
    "device",
    [
        # Una presa nel garage, non il garage.
        entity("switch.presa_garage", "Presa garage", "garage"),
        # Le luci non aprono niente.
        entity("light.luce_cancello", "Luce cancello", "garage"),
        # Già rosso, perché il tipo è giusto.
        entity("cover.cancello", "Cancello", "garage", device_class="gate"),
        # Script e pulsanti sono già rossi.
        entity("script.apri_cancello", "Apri cancello", None),
        entity("button.apri_portone", "Apri portone", "garage"),
        # Una tapparella su una portafinestra.
        entity("cover.tapparella", "Tapparella porta finestra", device_class="shutter"),
        entity("cover.porta_finestra", "Porta finestra", device_class="shutter"),
    ],
)
def test_harmless_names_are_left_alone(device: Entity) -> None:
    assert findings(house(device), Group.SAFETY) == []


def test_a_cover_named_like_a_garage_suggests_its_type() -> None:
    door = entity("cover.basculante", "Basculante", "garage", device_class="shutter")
    [finding] = findings(house(door), Group.SAFETY)

    assert "il garage, ma per la policy è giallo (dominio cover)" in finding.detail
    assert "«Mostra come»" in finding.fix


def test_the_users_own_exceptions_are_respected() -> None:
    policy = replace(POLICY, entity_risk={"switch.cancello": Risk.GREEN})
    gate = entity("switch.cancello", "Cancello", "garage")
    assert findings(house(gate), Group.SAFETY, policy) == []


def test_covers_without_type() -> None:
    plain = entity("cover.tapparella_bagno", "Tapparella bagno", "bagno")
    typed = entity("cover.tapparella_cucina", "Tapparella cucina", device_class="shutter")
    found = findings(house(plain, typed), Group.SAFETY)

    assert subjects(found) == ["«Tapparella bagno» (cover.tapparella_bagno)"]
    assert "la policy non lo sa" in found[0].problem


# --- Comprensione --------------------------------------------------------------


def test_devices_without_area() -> None:
    lamp = entity("light.lampada", "Lampada salotto", None)
    scene = entity("scene.buonanotte", "Buonanotte", None)  # una scena non sta in una stanza
    found = findings(house(lamp, scene), Group.UNDERSTANDING)

    assert subjects(found) == ["«Lampada salotto» (light.lampada)"]
    assert found[0].problem.startswith("Senza stanza")


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("Luce 7", "generico: dice cos'è, non quale"),
        ("Switch 1", "generico: dice cos'è, non quale"),
        ("Relè ch2", "generico: dice cos'è, non quale"),
        ("Shelly 1PM", "contiene la marca (shelly)"),
        ("Lampada a4c138f2", "contiene un codice"),
        ("light.cucina", "sembra un identificativo"),
        ("presa_cucina", "sembra un identificativo"),
        ("Kitchen light", "in inglese («kitchen», «light»)"),
    ],
)
def test_names_hard_to_say(name: str, problem: str) -> None:
    [finding] = findings(house(entity("light.x", name)), Group.UNDERSTANDING)
    assert finding.detail == problem


@pytest.mark.parametrize(
    "name", ["Plafoniera cucina", "Presa", "TV soggiorno", "Luce living", "Faretti 2 cucina"]
)
def test_good_names(name: str) -> None:
    assert findings(house(entity("light.x", name)), Group.UNDERSTANDING) == []


def test_a_good_alias_is_enough() -> None:
    lamp = entity("light.x", "Luce 7", aliases=("plafoniera",))
    assert findings(house(lamp), Group.UNDERSTANDING) == []
    still_bad = entity("light.x", "Luce 7", aliases=("Light 7",))
    assert len(findings(house(still_bad), Group.UNDERSTANDING)) == 1


def test_same_name_in_the_same_room() -> None:
    a = entity("light.a", "Lampada")
    b = entity("light.b", "Plafoniera", aliases=("lampada",))
    elsewhere = entity("light.c", "Lampada", "bagno")
    [finding] = findings(house(a, b, elsewhere), Group.UNDERSTANDING)

    assert finding.subject == "«Lampada» in Cucina"
    assert finding.detail == "light.a, light.b"


def test_same_name_for_two_places() -> None:
    catalog = house(
        areas=(
            Area("camera", "Camera", aliases=("camera da letto",)),
            Area("ospiti", "Camera ospiti", aliases=("Camera",)),
            Area("sopra", "Soppalco"),
        ),
        floors=(Floor("primo", "Primo piano", aliases=("soppalco",)),),
    )
    found = findings(catalog, Group.UNDERSTANDING)

    assert [(f.subject, f.detail) for f in found] == [
        ("«Camera»", "la stanza Camera, la stanza Camera ospiti"),
        ("«Soppalco»", "la stanza Soppalco, il piano Primo piano"),
    ]


# --- Corsia veloce ---------------------------------------------------------------


def test_entities_assist_cannot_call_by_name() -> None:
    only_alias = entity("cover.t", "Tapparella cucina", aliases=("persiana",), assist_name=False)
    nothing = entity("light.l", "Luce cucina", assist_name=False)
    fine = entity("light.ok", "Plafoniera cucina", assist_name=True)
    unknown = entity("light.forse", "Lampada cucina", assist_name=None)
    found = findings(house(only_alias, nothing, fine, unknown), Group.FAST_LANE)

    assert [(f.subject, f.detail) for f in found] == [
        ("«Tapparella cucina» (cover.t)", "solo come «persiana»"),
        ("«Luce cucina» (light.l)", "nemmeno per alias"),
    ]


def test_assist_name_comes_from_the_aliases(casa: dict[str, Any]) -> None:
    catalog = catalog_from_snapshot(casa, "assist")
    assert (
        catalog.entities["light.plafoniera_soggiorno"].assist_name is True
    )  # [None, "luce grande"]
    assert catalog.entities["cover.tapparella_soggiorno"].assist_name is False
    assert catalog.entities["light.cucina"].assist_name is None  # la casa di prova non lo dice


async def test_assist_name_from_home_assistant(client: HAClient) -> None:
    catalog = await load_catalog(client, "assist")
    assert catalog.entities["light.cucina"].assist_name is True
    assert catalog.entities["cover.tapparella_soggiorno"].assist_name is False


# --- Insieme -------------------------------------------------------------------


def test_the_test_house(casa: dict[str, Any]) -> None:
    catalog = catalog_from_snapshot(casa, "assist")
    found = verifica.check(catalog, POLICY)

    assert [(f.group, f.subject) for f in found] == [
        (Group.SAFETY, "«Presa caldaia» (switch.presa_caldaia)"),
        (Group.FAST_LANE, "«Tapparella soggiorno» (cover.tapparella_soggiorno)"),
    ]
    counts = verifica.risk_counts(catalog, POLICY)
    assert sum(counts.values()) == len(catalog.entities)


def test_render_groups_cases_of_the_same_kind() -> None:
    catalog = house(
        entity("switch.cancello", "Cancello", "garage"),
        entity("switch.portone", "Portone", "garage"),
        entity("light.a", "Lampada salotto", None),
    )

    assert verifica.render(verifica.check(catalog, POLICY)) == (
        "Sicurezza (2)\n"
        "- Il nome fa pensare a qualcosa di più delicato di come lo vede la policy:\n"
        "    «Cancello» (switch.cancello): un cancello, ma per la policy è verde (dominio switch)\n"
        "    «Portone» (switch.portone): un portone, ma per la policy è verde (dominio switch)\n"
        "  → Se è così, aggiungi alla policy, in [rischio.entita]:\n"
        '      "switch.cancello" = "rosso"\n'
        '      "switch.portone" = "rosso"\n'
        "\n"
        "Comprensione (1)\n"
        "- Senza stanza: Bartimaeus non sa dove sono, e una frase come «spegni la luce del "
        "bagno» non li trova:\n"
        "    «Lampada salotto» (light.a)\n"
        "  → Assegnali a una stanza in HA."
    )
    assert verifica.render([]) == ""
