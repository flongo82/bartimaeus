"""bartimaeus verify: the devices' names, rooms and types."""

from dataclasses import replace
from typing import Any

import pytest

from bartimaeus import verify
from bartimaeus.ha.catalog import Area, Catalog, Entity, Floor
from bartimaeus.ha.client import HAClient, HACommandError
from bartimaeus.ha.loader import catalog_from_snapshot, load_catalog
from bartimaeus.languages import Language, get_language
from bartimaeus.policy import Risk, load_policy
from bartimaeus.verify import Finding, Group, Pipeline

IT = get_language("it")
EN = get_language("en")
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


def findings(
    catalog: Catalog,
    group: Group | None = None,
    policy: Any = POLICY,
    language: Language = IT,
) -> list[Finding]:
    return [f for f in verify.check(catalog, policy, language) if group is None or f.group is group]


def subjects(found: list[Finding]) -> list[str]:
    return [f.subject for f in found]


# --- Safety ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("device", "what"),
    [
        (entity("switch.cancello", "Cancello", "garage"), "a gate"),
        (entity("switch.rele_cancello", "Relè cancello pedonale", "garage"), "a gate"),
        (entity("switch.gate", "Gate", "garage"), "a gate"),
        (entity("switch.apri_portone", "Apri portone", "garage"), "a main door"),
        (entity("input_boolean.allarme", "Allarme notte"), "an alarm"),
        # The name says little, but the alias does.
        (entity("switch.shelly_1", "Shelly 1", aliases=("apriporta",)), "a door"),
    ],
)
def test_access_disguised_as_something_harmless(device: Entity, what: str) -> None:
    [finding] = findings(house(device), Group.SAFETY)

    assert finding.detail.startswith(f"{what}, but for the policy it is green (domain ")
    assert finding.snippet == f'"{device.entity_id}" = "red"'


def test_heating_appliances_need_at_least_a_confirmation() -> None:
    stove = entity("switch.presa_stufa", "Presa stufa", "bagno")
    [finding] = findings(house(stove), Group.SAFETY)

    assert finding.detail == (
        "an appliance that heats (stufa), but for the policy it is green (domain switch)"
    )
    assert finding.snippet == '"switch.presa_stufa" = "yellow"'


@pytest.mark.parametrize(
    "device",
    [
        # A plug in the garage, not the garage.
        entity("switch.presa_garage", "Presa garage", "garage"),
        # Lights open nothing.
        entity("light.luce_cancello", "Luce cancello", "garage"),
        # Already red, because the type is right.
        entity("cover.cancello", "Cancello", "garage", device_class="gate"),
        # Scripts and buttons are already red.
        entity("script.apri_cancello", "Apri cancello", None),
        entity("button.apri_portone", "Apri portone", "garage"),
        # A blind on a French window.
        entity("cover.tapparella", "Tapparella porta finestra", device_class="shutter"),
        entity("cover.porta_finestra", "Porta finestra", device_class="shutter"),
    ],
)
def test_harmless_names_are_left_alone(device: Entity) -> None:
    assert findings(house(device), Group.SAFETY) == []


def test_a_cover_named_like_a_garage_suggests_its_type() -> None:
    door = entity("cover.basculante", "Basculante", "garage", device_class="shutter")
    [finding] = findings(house(door), Group.SAFETY)

    assert finding.detail == "the garage, but for the policy it is yellow (domain cover)"
    assert '"Show as"' in finding.fix


def test_the_users_own_exceptions_are_respected() -> None:
    policy = replace(POLICY, entity_risk={"switch.cancello": Risk.GREEN})
    gate = entity("switch.cancello", "Cancello", "garage")
    assert findings(house(gate), Group.SAFETY, policy) == []


def test_covers_without_type() -> None:
    plain = entity("cover.tapparella_bagno", "Tapparella bagno", "bagno")
    typed = entity("cover.tapparella_cucina", "Tapparella cucina", device_class="shutter")
    found = findings(house(plain, typed), Group.SAFETY)

    assert subjects(found) == ['"Tapparella bagno" (cover.tapparella_bagno)']
    assert "the policy does not know it" in found[0].problem


# --- Understanding --------------------------------------------------------------


def test_devices_without_area() -> None:
    lamp = entity("light.lampada", "Lampada salotto", None)
    scene = entity("scene.buonanotte", "Buonanotte", None)  # a scene is not in a room
    found = findings(house(lamp, scene), Group.UNDERSTANDING)

    assert subjects(found) == ['"Lampada salotto" (light.lampada)']
    assert found[0].problem.startswith("Without a room")


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("Luce 7", "generic: it says what it is, not which one"),
        ("Switch 1", "generic: it says what it is, not which one"),
        ("Relè ch2", "generic: it says what it is, not which one"),
        ("Shelly 1PM", "contains the brand (shelly)"),
        ("Lampada a4c138f2", "contains a code"),
        ("light.cucina", "looks like an identifier"),
        ("presa_cucina", "looks like an identifier"),
        ("Kitchen light", 'in English ("kitchen", "light")'),
    ],
)
def test_names_hard_to_say(name: str, problem: str) -> None:
    [finding] = findings(house(entity("light.x", name)), Group.UNDERSTANDING)
    assert finding.detail == problem
    assert finding.fix == (
        "Give it a name you would say out loud, "
        'or add an alias in Italian (e.g. "plafoniera cucina")'
    )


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


def test_english_names_are_fine_in_an_english_house() -> None:
    lamp = entity("light.x", "Kitchen ceiling light")
    assert findings(house(lamp), Group.UNDERSTANDING, language=EN) == []
    [finding] = findings(house(entity("light.y", "Light 7")), Group.UNDERSTANDING, language=EN)
    assert finding.detail == "generic: it says what it is, not which one"
    assert finding.fix.endswith('add an alias in English (e.g. "kitchen ceiling light")')


def test_same_name_in_the_same_room() -> None:
    a = entity("light.a", "Lampada")
    b = entity("light.b", "Plafoniera", aliases=("lampada",))
    elsewhere = entity("light.c", "Lampada", "bagno")
    [finding] = findings(house(a, b, elsewhere), Group.UNDERSTANDING)

    assert finding.subject == '"Lampada" in Cucina'
    assert finding.detail == "light.a, light.b"


def test_same_name_without_a_room() -> None:
    a = entity("scene.a", "Notte", None)
    b = entity("scene.b", "Notte", None)
    [finding] = findings(house(a, b), Group.UNDERSTANDING)

    assert finding.subject == '"Notte" without a room'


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
        ('"Camera"', "the room Camera, the room Camera ospiti"),
        ('"Soppalco"', "the room Soppalco, the floor Primo piano"),
    ]


# --- Fast lane ---------------------------------------------------------------


def test_entities_assist_cannot_call_by_name() -> None:
    only_alias = entity("cover.t", "Tapparella cucina", aliases=("persiana",), assist_name=False)
    nothing = entity("light.l", "Luce cucina", assist_name=False)
    fine = entity("light.ok", "Plafoniera cucina", assist_name=True)
    unknown = entity("light.forse", "Lampada cucina", assist_name=None)
    found = findings(house(only_alias, nothing, fine, unknown), Group.FAST_LANE)

    assert [(f.subject, f.detail) for f in found] == [
        ('"Tapparella cucina" (cover.t)', 'only as "persiana"'),
        ('"Luce cucina" (light.l)', "not even by alias"),
    ]


def test_assist_name_comes_from_the_aliases(house: dict[str, Any]) -> None:
    catalog = catalog_from_snapshot(house, "assist")
    # Its aliases are [None, "luce grande"].
    assert catalog.entities["light.plafoniera_soggiorno"].assist_name is True
    assert catalog.entities["cover.tapparella_soggiorno"].assist_name is False
    assert catalog.entities["light.cucina"].assist_name is None  # the sample house doesn't say


async def test_assist_name_from_home_assistant(client: HAClient) -> None:
    catalog = await load_catalog(client, "assist")
    assert catalog.entities["light.cucina"].assist_name is True
    assert catalog.entities["cover.tapparella_soggiorno"].assist_name is False


# --- Assist pipelines ----------------------------------------------------------------


def bartimaeus_agent(entity_id: str = "conversation.bartimaeus") -> dict[str, Any]:
    """The registry entry of the conversation agent made by Bartimaeus's integration."""
    return {"entity_id": entity_id, "device_id": None, "area_id": None, "platform": "bartimaeus"}


def pipeline(name: str, engine: str, *, prefer_local: bool) -> dict[str, Any]:
    return {
        "id": name.lower(),
        "name": name,
        "conversation_engine": engine,
        "prefer_local_intents": prefer_local,
    }


def test_pipelines_where_home_assistant_answers_first() -> None:
    pipelines = [
        Pipeline("Bartimaeus", uses_bartimaeus=True, prefer_local_intents=True),
        Pipeline("Bartimaeus slow", uses_bartimaeus=True, prefer_local_intents=False),
        # HA's own agent has no policy to go around.
        Pipeline("Home Assistant", uses_bartimaeus=False, prefer_local_intents=True),
    ]
    found = verify.check(house(), POLICY, IT, pipelines)

    assert [(f.group, f.subject) for f in found] == [(Group.SAFETY, '"Bartimaeus"')]
    assert "Prefer handling commands locally" in found[0].fix


async def test_pipelines_from_home_assistant(
    fake_ha: Any, client: HAClient, house: dict[str, Any]
) -> None:
    # The agent was renamed: what counts is the integration that made it.
    house["entity_registry"].append(bartimaeus_agent("conversation.mago"))
    house["pipelines"] = [
        pipeline("Bartimaeus", "conversation.mago", prefer_local=True),
        pipeline("Home Assistant", "conversation.home_assistant", prefer_local=True),
        {"id": "01abc", "name": None, "conversation_engine": "conversation.mago"},
    ]

    assert await verify.load_pipelines(client) == [
        Pipeline("Bartimaeus", uses_bartimaeus=True, prefer_local_intents=True),
        Pipeline("Home Assistant", uses_bartimaeus=False, prefer_local_intents=True),
        Pipeline("01abc", uses_bartimaeus=True, prefer_local_intents=False),
    ]


async def test_no_pipelines_without_assist() -> None:
    class NoAssist:
        async def command(self, kind: str, **fields: Any) -> Any:
            if kind.startswith("assist_pipeline/"):
                raise HACommandError("unknown_command", "Unknown command.")
            return [bartimaeus_agent()]

    assert await verify.load_pipelines(NoAssist()) == []  # type: ignore[arg-type]


# --- All together ----------------------------------------------------------------


def test_the_sample_house(house: dict[str, Any]) -> None:
    catalog = catalog_from_snapshot(house, "assist")
    found = verify.check(catalog, POLICY, IT)

    assert [(f.group, f.subject) for f in found] == [
        (Group.SAFETY, '"Presa caldaia" (switch.presa_caldaia)'),
        (Group.FAST_LANE, '"Tapparella soggiorno" (cover.tapparella_soggiorno)'),
    ]
    counts = verify.risk_counts(catalog, POLICY)
    assert sum(counts.values()) == len(catalog.entities)


def test_render_groups_cases_of_the_same_kind() -> None:
    catalog = house(
        entity("switch.cancello", "Cancello", "garage"),
        entity("switch.portone", "Portone", "garage"),
        entity("light.a", "Lampada salotto", None),
    )

    assert verify.render(verify.check(catalog, POLICY, IT)) == (
        "Safety (2)\n"
        "- The name suggests something more sensitive than the policy thinks:\n"
        '    "Cancello" (switch.cancello): a gate, but for the policy it is green (domain switch)\n'
        '    "Portone" (switch.portone): a main door, but for the policy it is green '
        "(domain switch)\n"
        "  → If so, add to the policy, in [risk.entities]:\n"
        '      "switch.cancello" = "red"\n'
        '      "switch.portone" = "red"\n'
        "\n"
        "Understanding (1)\n"
        "- Without a room: Bartimaeus does not know where they are, and a sentence like "
        '"turn off the bathroom light" does not find them:\n'
        '    "Lampada salotto" (light.a)\n'
        "  → Assign them to a room in HA."
    )
    assert verify.render([]) == ""


def test_the_report_is_in_english_whatever_the_house_speaks() -> None:
    gate = entity("switch.cancello", "Cancello", "garage")
    strict = replace(POLICY, domain_risk={**POLICY.domain_risk, "switch": Risk.YELLOW})
    [finding] = findings(house(gate), Group.SAFETY, strict)
    # The rule comes from the English pack, not from the house's Italian one.
    assert finding.detail == "a gate, but for the policy it is yellow (domain switch)"
