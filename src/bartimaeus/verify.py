"""Check how the house is described in Home Assistant: names, rooms and types.

Bartimaeus understands "kitchen ceiling light" well, "Light 7" much less.
And its safety depends on how HA describes the devices: a gate registered as
a switch is, for the policy, a switch, that is green. This module reads the
catalog and reports what is worth fixing in HA or in the policy.

It also checks the Assist pipelines that use Bartimaeus: one that lets Home
Assistant run the simple commands by itself goes around policy and
confirmations.

These are heuristics: they point at what probably needs fixing, not at what
is surely wrong. They change nothing, neither in HA nor in the policy. The
words they look for in names come from the language pack of the house.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.ha.client import HAClient, HACommandError
from bartimaeus.languages import Language, get_language
from bartimaeus.policy import PolicyConfig, Risk, entity_risk

# The report is in English, like the rest of the command line.
_ENGLISH = get_language("en")


class Group(StrEnum):
    SAFETY = "Safety"
    UNDERSTANDING = "Understanding"
    FAST_LANE = "Fast lane"


@dataclass(frozen=True)
class Finding:
    group: Group
    # The problem and the fix, the same for every case of the same kind:
    # the report lists those cases together.
    problem: str
    fix: str
    # What it is about: "Name" (entity_id), or a room name.
    subject: str
    # What is particular about this case.
    detail: str = ""
    # A line to copy, for example into the policy.
    snippet: str = ""


# --- Safety ------------------------------------------------------------------

# Domains where such a name means the device really opens or heats.
# Not lights: "Garage light" is the light of the garage.
_ACTING = frozenset(
    {"switch", "button", "input_button", "input_boolean", "script", "automation", "cover", "fan"}
)

_RISKY_NAME = "The name suggests something more sensitive than the policy thinks"
_RISKY_FIX = "If so, add to the policy, in [risk.entities]"
_RISKY_COVER_FIX = (
    'If so, set the type in HA ("Show as": garage, gate or door), '
    "or add to the policy, in [risk.entities]"
)


def _risky_names(catalog: Catalog, policy: PolicyConfig, language: Language) -> Iterator[Finding]:
    for entity in _sorted(catalog.entities.values()):
        if entity.domain not in _ACTING or entity.entity_id in policy.entity_risk:
            continue  # the exceptions in the policy were decided by the user
        suggested = _suggests(entity, language)
        if suggested is None:
            continue
        what, needed = suggested
        risk, rule = entity_risk(entity, catalog, policy)
        if risk >= needed:
            continue
        cover = entity.domain == "cover" and needed is Risk.RED
        yield Finding(
            Group.SAFETY,
            _RISKY_NAME,
            _RISKY_COVER_FIX if cover else _RISKY_FIX,
            _subject(entity),
            f"{what}, but for the policy it is {risk.label} ({_ENGLISH.rule(rule)})",
            f'"{entity.entity_id}" = "{needed.label}"',
        )


def _suggests(entity: Entity, language: Language) -> tuple[str, Risk] | None:
    """What the name (or an alias) suggests, and the minimum risk that follows."""
    phrases = [entity.name, *entity.aliases]
    for phrase in phrases:
        if (head := _head(phrase, language)) in language.access_words:
            return language.access_words[head], Risk.RED
    if entity.domain == "cover":
        return None
    for phrase in phrases:
        if hit := next((w for w in _words(phrase) if w in language.heat_words), None):
            return f"an appliance that heats ({hit})", Risk.YELLOW
    return None


def _head(phrase: str, language: Language) -> str:
    """The main word of a name: the first one after "relay", "open" and the like.

    "Garage plug" is a plug (in the garage), "Relay gate" is the gate.
    """
    words = _words(phrase)
    while words and words[0] in language.actuator_words:
        words.pop(0)
    if not words:
        return ""
    if (pair := tuple(words[:2])) in language.compound_heads:
        return language.compound_heads[pair]
    return words[0]


def _covers_without_type(
    catalog: Catalog, policy: PolicyConfig, language: Language
) -> Iterator[Finding]:
    for entity in _sorted(catalog.entities.values()):
        if entity.domain != "cover" or entity.device_class:
            continue
        if entity.entity_id in policy.entity_risk or _suggests(entity, language) is not None:
            continue  # decided in the policy, or already reported for its name
        yield Finding(
            Group.SAFETY,
            "Covers without a type: if one is a garage, a gate or a door, the policy "
            "does not know it and treats it as a blind",
            'Set the type in HA ("Show as" in the entity\'s settings)',
            _subject(entity),
        )


# --- Understanding ---------------------------------------------------------------

# Domains of devices that sit in a precise place of the house.
_PLACED = frozenset(
    "light switch cover climate fan media_player lock valve vacuum humidifier water_heater "
    "alarm_control_panel siren camera lawn_mower remote".split()
)

# Brands and platforms: the same in every language.
_BRANDS = frozenset(
    "shelly sonoff tasmota tuya zigbee z2m esphome esp esp32 esp8266 tradfri ikea hue philips "
    "aqara xiaomi mijia broadlink meross tapo tplink kasa gosund nous athom lumi moes "
    "zemismart yeelight wiz govee switchbot fibaro zwave".split()
)
_ENTITY_ID = re.compile(r"[a-z_]+\.[a-z0-9_]+")
_HEX = re.compile(r"(0x)?[0-9a-f]{6,}")
_NUMBERED = re.compile(r"\d+|[a-z]{1,3}\d+|\d+[a-z]{1,3}")


def _without_area(catalog: Catalog) -> Iterator[Finding]:
    for entity in _sorted(catalog.entities.values()):
        if entity.domain in _PLACED and catalog.area_of(entity) is None:
            yield Finding(
                Group.UNDERSTANDING,
                "Without a room: Bartimaeus does not know where they are, and a sentence "
                'like "turn off the bathroom light" does not find them',
                "Assign them to a room in HA",
                _subject(entity),
            )


def _names(catalog: Catalog, language: Language) -> Iterator[Finding]:
    """Names not suited to the voice, unless an alias already gives a good one."""
    for entity in _sorted(catalog.entities.values()):
        problem = _name_problem(entity.name, entity.entity_id, language)
        if problem is None or any(
            _name_problem(a, entity.entity_id, language) is None for a in entity.aliases
        ):
            continue
        yield Finding(
            Group.UNDERSTANDING,
            "Names not suited to the voice",
            "Give it a name you would say out loud, or add an alias in "
            f'{language.name} (e.g. "{language.alias_example}")',
            _subject(entity),
            problem,
        )


def _name_problem(name: str, entity_id: str, language: Language) -> str | None:
    words = _words(name)
    if not words or name == entity_id or "_" in name or _ENTITY_ID.fullmatch(name.strip()):
        return "looks like an identifier"
    if any(_HEX.fullmatch(w) and re.search(r"\d", w) and re.search(r"[a-f]", w) for w in words):
        return "contains a code"
    if brands := [w for w in words if w in _BRANDS]:
        return f"contains the brand ({brands[0]})"
    numbered = any(_NUMBERED.fullmatch(w) for w in words)
    if numbered and all(w in language.generic_words or _NUMBERED.fullmatch(w) for w in words):
        return "generic: it says what it is, not which one"
    if foreign := list(dict.fromkeys(w for w in words if w in language.foreign_words)):
        quoted = ", ".join(f'"{w}"' for w in foreign)
        return f"in {language.foreign_language} ({quoted})"
    return None


def _duplicates(catalog: Catalog) -> Iterator[Finding]:
    """The same name (or alias) for more than one device in the same room."""
    # Room -> normalized name -> (the name as written, the entities that use it).
    by_place: dict[str | None, dict[str, tuple[str, list[Entity]]]] = {}
    for entity in _sorted(catalog.entities.values()):
        area = catalog.area_of(entity)
        names = by_place.setdefault(area.area_id if area else None, {})
        for text in (entity.name, *entity.aliases):
            if phrase := _normalize(text):
                _, users = names.setdefault(phrase, (text, []))
                if entity not in users:
                    users.append(entity)
    for area_id, names in by_place.items():
        area = catalog.areas.get(area_id) if area_id else None
        where = f"in {area.name}" if area else "without a room"
        reported: set[tuple[str, ...]] = set()
        for text, entities in names.values():
            ids = tuple(e.entity_id for e in entities)
            if len(entities) < 2 or ids in reported:
                continue
            reported.add(ids)
            yield Finding(
                Group.UNDERSTANDING,
                "The same name for more than one device in the same room",
                "Tell them apart by name or with an alias; if they are the same thing seen by "
                "two integrations, expose to Assist only the one you need",
                f'"{text}" {where}',
                ", ".join(ids),
            )


def _place_duplicates(catalog: Catalog) -> Iterator[Finding]:
    """The same name (or alias) for more than one room or floor."""
    places: dict[str, tuple[str, list[str]]] = {}
    named = [(f"the room {a.name}", (a.name, *a.aliases)) for a in catalog.areas.values()]
    named += [(f"the floor {f.name}", (f.name, *f.aliases)) for f in catalog.floors.values()]
    for owner, texts in named:
        for text in texts:
            if phrase := _normalize(text):
                _, owners = places.setdefault(phrase, (text, []))
                if owner not in owners:
                    owners.append(owner)
    for text, owners in places.values():
        if len(owners) > 1:
            yield Finding(
                Group.UNDERSTANDING,
                "The same name for more than one room or floor",
                "Change the name or the alias in HA",
                f'"{text}"',
                ", ".join(owners),
            )


# --- Fast lane -------------------------------------------------------------------


def _assist_names(catalog: Catalog) -> Iterator[Finding]:
    for entity in _sorted(catalog.entities.values()):
        if entity.assist_name is not False:
            continue
        aliases = ", ".join(f'"{a}"' for a in entity.aliases)
        yield Finding(
            Group.FAST_LANE,
            "Assist does not recognize them by name: said by name, only the agent understands "
            "them, more slowly",
            "In HA, among the entity's aliases, put the name back too",
            _subject(entity),
            f"only as {aliases}" if aliases else "not even by alias",
        )


# --- Assist pipelines ----------------------------------------------------------------


@dataclass(frozen=True)
class Pipeline:
    """An Assist pipeline, as far as Bartimaeus's safety is concerned."""

    name: str
    # Its conversation agent is the Bartimaeus integration.
    uses_bartimaeus: bool
    # "Prefer handling commands locally": HA's own sentences first, then the agent.
    prefer_local_intents: bool


async def load_pipelines(client: HAClient) -> list[Pipeline]:
    """The Assist pipelines of the house; none if Assist is not set up."""
    registry = await client.command("config/entity_registry/list")
    try:
        data = await client.command("assist_pipeline/pipeline/list")
    except HACommandError:  # unknown command: Assist is not loaded
        return []
    # The agent's entity ID can be renamed: the integration that made it cannot.
    agents = {e["entity_id"] for e in registry if e.get("platform") == "bartimaeus"}
    return [
        Pipeline(
            name=str(p.get("name") or p.get("id")),
            uses_bartimaeus=p.get("conversation_engine") in agents,
            prefer_local_intents=bool(p.get("prefer_local_intents")),
        )
        for p in data.get("pipelines", [])
    ]


def _local_commands(pipelines: Iterable[Pipeline]) -> Iterator[Finding]:
    for pipeline in pipelines:
        if pipeline.uses_bartimaeus and pipeline.prefer_local_intents:
            yield Finding(
                Group.SAFETY,
                "Assist pipelines with Bartimaeus where Home Assistant runs the simple commands "
                "by itself, without Bartimaeus's policy and confirmations",
                'In HA, Settings > Voice assistants, turn off "Prefer handling commands '
                'locally" in them (Bartimaeus has its own fast lane)',
                f'"{pipeline.name}"',
            )


# --- All together ----------------------------------------------------------------


def check(
    catalog: Catalog,
    policy: PolicyConfig,
    language: Language,
    pipelines: Iterable[Pipeline] = (),
) -> list[Finding]:
    """Everything worth fixing, most important first."""
    return [
        *_local_commands(pipelines),
        *_risky_names(catalog, policy, language),
        *_covers_without_type(catalog, policy, language),
        *_without_area(catalog),
        *_names(catalog, language),
        *_duplicates(catalog),
        *_place_duplicates(catalog),
        *_assist_names(catalog),
    ]


def risk_counts(catalog: Catalog, policy: PolicyConfig) -> Counter[Risk]:
    """How many entities are green, yellow and red for the policy."""
    return Counter(entity_risk(e, catalog, policy)[0] for e in catalog.entities.values())


def render(findings: Iterable[Finding]) -> str:
    """The report: by group, then by kind of problem; empty if there is nothing."""
    by_group: dict[Group, dict[tuple[str, str], list[Finding]]] = {}
    for finding in findings:
        kinds = by_group.setdefault(finding.group, {})
        kinds.setdefault((finding.problem, finding.fix), []).append(finding)
    blocks = []
    for group in Group:
        kinds = by_group.get(group)
        if not kinds:
            continue
        lines = [f"{group.value} ({sum(len(items) for items in kinds.values())})"]
        for (problem, fix), items in kinds.items():
            lines.append(f"- {problem}:")
            lines += [f"    {f.subject}" + (f": {f.detail}" if f.detail else "") for f in items]
            snippets = [f.snippet for f in items if f.snippet]
            lines.append(f"  → {fix}" + (":" if snippets else "."))
            lines += [f"      {snippet}" for snippet in snippets]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _subject(entity: Entity) -> str:
    return f'"{entity.name}" ({entity.entity_id})'


def _sorted(entities: Iterable[Entity]) -> list[Entity]:
    return sorted(entities, key=lambda e: e.entity_id)


def _normalize(text: str) -> str:
    return " ".join(_words(text))


def _words(text: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return [w for w in re.split(r"[^a-z0-9]+", plain) if w]
