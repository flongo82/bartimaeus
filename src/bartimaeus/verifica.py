"""Verifica di come la casa è descritta in Home Assistant: nomi, stanze e tipi.

Bartimaeus capisce bene "plafoniera cucina", molto meno "Luce 7". E la sua
sicurezza dipende da come HA descrive i dispositivi: un cancello registrato
come interruttore, per la policy, è un interruttore, cioè verde. Questo
modulo legge il catalogo e segnala cosa conviene sistemare in HA o nella
policy.

Sono euristiche: indicano ciò che probabilmente va sistemato, non ciò che è
sicuramente sbagliato. Non cambiano niente, né in HA né nella policy.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.policy import PolicyConfig, Risk, entity_risk


class Group(StrEnum):
    SAFETY = "Sicurezza"
    UNDERSTANDING = "Comprensione"
    FAST_LANE = "Corsia veloce"


@dataclass(frozen=True)
class Finding:
    group: Group
    # Il problema e il rimedio, uguali per tutti i casi dello stesso tipo:
    # nel rapporto i casi vengono elencati insieme.
    problem: str
    fix: str
    # Di cosa si parla: «Nome» (entity_id), oppure un nome di stanza.
    subject: str
    # Cosa c'è di particolare in questo caso.
    detail: str = ""
    # Una riga da copiare, per esempio nella policy.
    snippet: str = ""


# --- Sicurezza ---------------------------------------------------------------

# Parole che, come nome principale, indicano un accesso alla casa o un
# impianto delicato: un dispositivo così dovrebbe essere rosso.
_ACCESS = {
    "cancello": "un cancello",
    "cancelletto": "un cancello",
    "gate": "un cancello",
    "portone": "un portone",
    "garage": "il garage",
    "basculante": "il garage",
    "porta": "una porta",
    "apriporta": "una porta",
    "door": "una porta",
    "serratura": "una serratura",
    "chiavistello": "una serratura",
    "lock": "una serratura",
    "allarme": "un allarme",
    "antifurto": "un allarme",
    "alarm": "un allarme",
    "valvola": "una valvola",
    "elettrovalvola": "una valvola",
    "valve": "una valvola",
    "gas": "il gas",
}
# Parole che indicano un apparecchio che scalda: almeno una conferma.
_HEAT = frozenset(
    "stufa stufetta forno fornello fornelli piastra scaldabagno boiler caldaia bollitore "
    "termoventilatore termoconvettore ferro heater oven stove kettle".split()
)
# Parole che in un nome precedono la cosa comandata: "Relè cancello", "Apri cancello".
_ACTUATOR = frozenset(
    "rele relay shelly sonoff interruttore comando apertura apri chiudi attiva pulsante "
    "contatto uscita switch modulo attuatore impulso open il lo la l i gli le del della "
    "dello the".split()
)
# Domini in cui un nome così vuol dire che il dispositivo apre o scalda davvero.
# Le luci no: "Luce garage" è la luce del garage.
_ACTING = frozenset(
    {"switch", "button", "input_button", "input_boolean", "script", "automation", "cover", "fan"}
)

_RISKY_NAME = "Il nome fa pensare a qualcosa di più delicato di come lo vede la policy"
_RISKY_FIX = "Se è così, aggiungi alla policy, in [rischio.entita]"
_RISKY_COVER_FIX = (
    "Se è così, imposta il tipo in HA («Mostra come»: garage, cancello o porta), "
    "oppure aggiungi alla policy, in [rischio.entita]"
)


def _risky_names(catalog: Catalog, policy: PolicyConfig) -> Iterator[Finding]:
    for entity in _sorted(catalog.entities.values()):
        if entity.domain not in _ACTING or entity.entity_id in policy.entity_risk:
            continue  # le eccezioni nella policy le ha decise l'utente
        suggested = _suggests(entity)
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
            f"{what}, ma per la policy è {risk.label} ({rule})",
            f'"{entity.entity_id}" = "{needed.label}"',
        )


def _suggests(entity: Entity) -> tuple[str, Risk] | None:
    """Cosa fa pensare il nome (o un alias) e il rischio minimo che ne segue."""
    phrases = [entity.name, *entity.aliases]
    for phrase in phrases:
        if (head := _head(phrase)) in _ACCESS:
            return _ACCESS[head], Risk.RED
    if entity.domain == "cover":
        return None
    for phrase in phrases:
        if hit := next((w for w in _words(phrase) if w in _HEAT), None):
            return f"un apparecchio che scalda ({hit})", Risk.YELLOW
    return None


def _head(phrase: str) -> str:
    """La parola principale di un nome: la prima dopo "relè", "apri" e simili.

    "Presa garage" è una presa (nel garage), "Relè cancello" è il cancello.
    """
    words = _words(phrase)
    while words and words[0] in _ACTUATOR:
        words.pop(0)
    if not words:
        return ""
    if words[:2] == ["porta", "finestra"]:
        return "portafinestra"
    return words[0]


def _covers_without_type(catalog: Catalog, policy: PolicyConfig) -> Iterator[Finding]:
    for entity in _sorted(catalog.entities.values()):
        if entity.domain != "cover" or entity.device_class:
            continue
        if entity.entity_id in policy.entity_risk or _suggests(entity) is not None:
            continue  # deciso nella policy, o già segnalato per il nome
        yield Finding(
            Group.SAFETY,
            "Tapparelle senza tipo: se una è un garage, un cancello o una porta, la policy "
            "non lo sa e la tratta come una tapparella",
            "Imposta il tipo in HA («Mostra come» nelle impostazioni dell'entità)",
            _subject(entity),
        )


# --- Comprensione --------------------------------------------------------------

# Domini di dispositivi che stanno in un posto preciso della casa.
_PLACED = frozenset(
    "light switch cover climate fan media_player lock valve vacuum humidifier water_heater "
    "alarm_control_panel siren camera lawn_mower remote".split()
)

_GENERIC = frozenset(
    "luce luci lampada lampadina faretto faretti presa prese interruttore rele relay switch "
    "light lights lamp bulb plug socket outlet tapparella cover sensore sensor dispositivo "
    "device canale channel ch uscita output termostato thermostat ventilatore fan modulo "
    "module gruppo group nuovo new unnamed entity entita".split()
)
_BRANDS = frozenset(
    "shelly sonoff tasmota tuya zigbee z2m esphome esp esp32 esp8266 tradfri ikea hue philips "
    "aqara xiaomi mijia broadlink meross tapo tplink kasa gosund nous athom lumi moes "
    "zemismart yeelight wiz govee switchbot fibaro zwave".split()
)
# Parole inglesi frequenti nei nomi dei dispositivi. Mancano quelle usate anche
# in italiano (garage, tv, living, hall, led, spot, strip).
_ENGLISH = frozenset(
    "light lights lamp bulb switch plug socket outlet ceiling kitchen bedroom bathroom room "
    "dining door window blind blinds shutter curtain curtains gate heater heating thermostat "
    "sensor temperature humidity motion office kids master guest front back main upstairs "
    "downstairs outdoor outside indoor garden porch hallway stairs lock alarm speaker fan "
    "desk bed table power energy battery the of and left right entrance entry".split()
)
_ENTITY_ID = re.compile(r"[a-z_]+\.[a-z0-9_]+")
_HEX = re.compile(r"(0x)?[0-9a-f]{6,}")
_NUMBERED = re.compile(r"\d+|[a-z]{1,3}\d+|\d+[a-z]{1,3}")


def _without_area(catalog: Catalog) -> Iterator[Finding]:
    for entity in _sorted(catalog.entities.values()):
        if entity.domain in _PLACED and catalog.area_of(entity) is None:
            yield Finding(
                Group.UNDERSTANDING,
                "Senza stanza: Bartimaeus non sa dove sono, e una frase come "
                "«spegni la luce del bagno» non li trova",
                "Assegnali a una stanza in HA",
                _subject(entity),
            )


def _names(catalog: Catalog) -> Iterator[Finding]:
    """Nomi poco adatti alla voce, a meno che un alias non ne dia già uno buono."""
    for entity in _sorted(catalog.entities.values()):
        problem = _name_problem(entity.name, entity.entity_id)
        if problem is None or any(
            _name_problem(a, entity.entity_id) is None for a in entity.aliases
        ):
            continue
        yield Finding(
            Group.UNDERSTANDING,
            "Nomi poco adatti alla voce",
            "Dagli un nome che diresti a voce, o aggiungi un alias in italiano "
            "(es. «plafoniera cucina»)",
            _subject(entity),
            problem,
        )


def _name_problem(name: str, entity_id: str) -> str | None:
    words = _words(name)
    if not words or name == entity_id or "_" in name or _ENTITY_ID.fullmatch(name.strip()):
        return "sembra un identificativo"
    if any(_HEX.fullmatch(w) and re.search(r"\d", w) and re.search(r"[a-f]", w) for w in words):
        return "contiene un codice"
    if brands := [w for w in words if w in _BRANDS]:
        return f"contiene la marca ({brands[0]})"
    numbered = any(_NUMBERED.fullmatch(w) for w in words)
    if numbered and all(w in _GENERIC or _NUMBERED.fullmatch(w) for w in words):
        return "generico: dice cos'è, non quale"
    if english := list(dict.fromkeys(w for w in words if w in _ENGLISH)):
        return "in inglese (" + ", ".join(f"«{w}»" for w in english) + ")"
    return None


def _duplicates(catalog: Catalog) -> Iterator[Finding]:
    """Lo stesso nome (o alias) per più dispositivi della stessa stanza."""
    # Stanza -> nome normalizzato -> (il nome com'è scritto, le entità che lo usano).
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
        where = f"in {area.name}" if area else "senza stanza"
        reported: set[tuple[str, ...]] = set()
        for text, entities in names.values():
            ids = tuple(e.entity_id for e in entities)
            if len(entities) < 2 or ids in reported:
                continue
            reported.add(ids)
            yield Finding(
                Group.UNDERSTANDING,
                "Lo stesso nome per più dispositivi della stessa stanza",
                "Distinguili col nome o con un alias; se sono la stessa cosa vista da due "
                "integrazioni, esponi ad Assist solo quella che serve",
                f"«{text}» {where}",
                ", ".join(ids),
            )


def _place_duplicates(catalog: Catalog) -> Iterator[Finding]:
    """Lo stesso nome (o alias) per più stanze o piani."""
    places: dict[str, tuple[str, list[str]]] = {}
    named = [(f"la stanza {a.name}", (a.name, *a.aliases)) for a in catalog.areas.values()]
    named += [(f"il piano {f.name}", (f.name, *f.aliases)) for f in catalog.floors.values()]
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
                "Lo stesso nome per più stanze o piani",
                "Cambia il nome o l'alias in HA",
                f"«{text}»",
                ", ".join(owners),
            )


# --- Corsia veloce ---------------------------------------------------------------


def _assist_names(catalog: Catalog) -> Iterator[Finding]:
    for entity in _sorted(catalog.entities.values()):
        if entity.assist_name is not False:
            continue
        aliases = ", ".join(f"«{a}»" for a in entity.aliases)
        yield Finding(
            Group.FAST_LANE,
            "Assist non le riconosce per nome: dette per nome, le capisce solo l'agente, più lento",
            "In HA, tra gli alias dell'entità, rimetti anche il nome",
            _subject(entity),
            f"solo come {aliases}" if aliases else "nemmeno per alias",
        )


# --- Insieme -------------------------------------------------------------------


def check(catalog: Catalog, policy: PolicyConfig) -> list[Finding]:
    """Tutto ciò che conviene sistemare, dal più importante."""
    return [
        *_risky_names(catalog, policy),
        *_covers_without_type(catalog, policy),
        *_without_area(catalog),
        *_names(catalog),
        *_duplicates(catalog),
        *_place_duplicates(catalog),
        *_assist_names(catalog),
    ]


def risk_counts(catalog: Catalog, policy: PolicyConfig) -> Counter[Risk]:
    """Quante entità sono verdi, gialle e rosse per la policy."""
    return Counter(entity_risk(e, catalog, policy)[0] for e in catalog.entities.values())


def render(findings: Iterable[Finding]) -> str:
    """Il rapporto: per gruppo, poi per tipo di problema; vuoto se non c'è niente."""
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
    return f"«{entity.name}» ({entity.entity_id})"


def _sorted(entities: Iterable[Entity]) -> list[Entity]:
    return sorted(entities, key=lambda e: e.entity_id)


def _normalize(text: str) -> str:
    return " ".join(_words(text))


def _words(text: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return [w for w in re.split(r"[^a-z0-9]+", plain) if w]
