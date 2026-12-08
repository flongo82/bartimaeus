"""Catalogo delle capacità di casa, costruito dai dati di Home Assistant.

Il catalogo è la mappa che Bartimaeus usa per sapere cosa esiste (piani,
stanze, dispositivi, entità) e cosa si può fare con ogni entità (i servizi
di HA compatibili con essa). Questo modulo non fa I/O: riceve i dati grezzi
già scaricati (vedi `loader.py`) e li organizza.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any


@dataclass(frozen=True)
class Floor:
    floor_id: str
    name: str
    level: int | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Area:
    area_id: str
    name: str
    floor_id: str | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Device:
    device_id: str
    name: str
    area_id: str | None = None
    manufacturer: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class Entity:
    entity_id: str
    name: str
    aliases: tuple[str, ...] = ()
    area_id: str | None = None
    device_id: str | None = None
    device_class: str | None = None
    supported_features: int = 0
    state: str = "unknown"
    attributes: Mapping[str, Any] = field(default_factory=dict)
    # True se Assist la riconosce anche per nome, False se solo per alias
    # (in HA 2026 il nome è un alias come gli altri), None se non si sa.
    assist_name: bool | None = None

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]


@dataclass(frozen=True)
class ServiceField:
    name: str
    required: bool = False
    selector: Mapping[str, Any] = field(default_factory=dict)
    description: str = ""


@dataclass(frozen=True)
class TargetFilter:
    """Quali entità un servizio accetta come bersaglio.

    `feature_masks`: basta soddisfarne una, ma tutti i bit di quella.
    """

    domains: frozenset[str] | None = None
    feature_masks: tuple[int, ...] = ()

    def matches(self, entity: Entity) -> bool:
        if self.domains is not None and entity.domain not in self.domains:
            return False
        if not self.feature_masks:
            return True
        return any(entity.supported_features & mask == mask for mask in self.feature_masks)


@dataclass(frozen=True)
class Service:
    domain: str
    service: str
    name: str = ""
    description: str = ""
    fields: tuple[ServiceField, ...] = ()
    targets_entities: bool = False
    target_filters: tuple[TargetFilter, ...] = ()

    def applies_to(self, entity: Entity) -> bool:
        """Vero se il servizio è un'azione del dominio dell'entità e la accetta come bersaglio.

        I servizi generici di altri domini (es. `homeassistant.turn_on`) sono
        esclusi di proposito: l'agente usa quelli specifici del dominio.
        """
        if not self.targets_entities or self.domain != entity.domain:
            return False
        return not self.target_filters or any(f.matches(entity) for f in self.target_filters)


@dataclass
class RawHAData:
    """Risposte grezze dei comandi WebSocket di Home Assistant."""

    floors: list[dict[str, Any]]
    areas: list[dict[str, Any]]
    devices: list[dict[str, Any]]
    entity_registry: list[dict[str, Any]]
    # config/entity_registry/get_entries: contiene alias e device_class.
    entity_details: Mapping[str, Mapping[str, Any] | None]
    states: list[dict[str, Any]]
    services: Mapping[str, Mapping[str, Any]]
    # Entità esposte ad Assist; None = nessun filtro.
    exposed: set[str] | None = None


@dataclass(frozen=True)
class CatalogDiff:
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.changed)


@dataclass
class Catalog:
    floors: dict[str, Floor]
    areas: dict[str, Area]
    devices: dict[str, Device]
    entities: dict[str, Entity]
    services: dict[str, dict[str, Service]]

    def actions_for(self, entity: Entity) -> list[Service]:
        services = self.services.get(entity.domain, {})
        return [services[name] for name in sorted(services) if services[name].applies_to(entity)]

    def area_of(self, entity: Entity) -> Area | None:
        return self.areas.get(entity.area_id) if entity.area_id else None

    def floor_of(self, area: Area | None) -> Floor | None:
        return self.floors.get(area.floor_id) if area and area.floor_id else None

    def update_state(self, entity_id: str, state: Mapping[str, Any]) -> bool:
        """Aggiorna stato e attributi di un'entità nota; False se non è nel catalogo."""
        entity = self.entities.get(entity_id)
        if entity is None:
            return False
        attributes = state.get("attributes", {})
        self.entities[entity_id] = replace(
            entity,
            state=state.get("state", entity.state),
            attributes=attributes,
            name=attributes.get("friendly_name") or entity.name,
        )
        return True

    def resolve_area(self, text: str) -> set[str]:
        """Le stanze indicate da un testo: id, nome o alias di una stanza o di un piano."""
        wanted = _normalize(text)
        if not wanted:
            return set()
        for area in self.areas.values():
            if wanted in {_normalize(n) for n in (area.area_id, area.name, *area.aliases)}:
                return {area.area_id}
        for floor in self.floors.values():
            if wanted in {_normalize(n) for n in (floor.floor_id, floor.name, *floor.aliases)}:
                return {a.area_id for a in self.areas.values() if a.floor_id == floor.floor_id}
        tokens = _tokens(text)
        return {
            area.area_id
            for area in self.areas.values()
            if tokens and _all_match(tokens, _words(area.name, *area.aliases))
        }

    def search(
        self,
        text: str = "",
        *,
        area: str | None = None,
        domain: str | None = None,
        limit: int = 20,
    ) -> list[Entity]:
        """Cerca entità per nome, alias, stanza e tipo, tollerando singolare/plurale.

        Restituisce solo il gruppo migliore: le entità che corrispondono al
        maggior numero di parole cercate (a parità, prima le corrispondenze esatte).
        """
        candidates = [e for e in self.entities.values() if domain is None or e.domain == domain]
        if area is not None:
            area_ids = self.resolve_area(area)
            candidates = [e for e in candidates if e.area_id in area_ids]

        tokens = _tokens(text)
        if not tokens:
            return sorted(candidates, key=lambda e: e.entity_id)[:limit]

        scored: list[tuple[int, int, Entity]] = []
        for entity in candidates:
            words = self._search_words(entity)
            matched = [t for t in tokens if any(_similar(t, w) for w in words)]
            if matched:
                exact = sum(1 for t in matched if t in words)
                scored.append((len(matched), exact, entity))
        if not scored:
            return []
        best = max(matched for matched, _, _ in scored)
        top = [(exact, e) for matched, exact, e in scored if matched == best]
        top.sort(key=lambda item: (-item[0], item[1].entity_id))
        return [e for _, e in top[:limit]]

    def render_compact(self) -> str:
        """Descrizione compatta del catalogo, pensata per il prompt dell'agente.

        Contiene solo informazioni stabili (niente stati) in ordine
        deterministico: il testo cambia solo quando cambia la casa, così la
        cache del prompt resta valida.
        """
        grouped: dict[str | None, dict[str | None, list[Entity]]] = {}
        for entity in self.entities.values():
            area = self.area_of(entity)
            floor = self.floor_of(area)
            floor_id = floor.floor_id if floor else None
            area_id = area.area_id if area else None
            grouped.setdefault(floor_id, {}).setdefault(area_id, []).append(entity)

        lines: list[str] = []
        for floor_id in sorted(grouped, key=self._floor_sort_key):
            floor = self.floors.get(floor_id) if floor_id else None
            floor_title = _with_aliases(floor.name, floor.aliases) if floor else "Senza piano"
            lines.append(f"# {floor_title}")
            areas = grouped[floor_id]
            for area_id in sorted(areas, key=self._area_sort_key):
                area = self.areas.get(area_id) if area_id else None
                area_title = _with_aliases(area.name, area.aliases) if area else "Senza stanza"
                lines.append(f"## {area_title}")
                for entity in sorted(areas[area_id], key=lambda e: e.entity_id):
                    lines.append(self.render_entity(entity))
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def render_service_fields(self) -> str:
        """Parametri delle azioni usabili sulle entità del catalogo, un'azione per riga.

        Es. '- cover.set_cover_position: position (obbligatorio, numero 0–100 %)'.
        Le azioni senza parametri non compaiono.
        """
        used: dict[str, Service] = {}
        for entity in self.entities.values():
            for service in self.actions_for(entity):
                used[f"{service.domain}.{service.service}"] = service
        lines = []
        for key in sorted(used):
            fields = [_describe_field(f) for f in used[key].fields]
            if fields:
                lines.append(f"- {key}: {', '.join(fields)}")
        return "\n".join(lines)

    def render_states(self, entity_ids: Iterable[str] | None = None) -> str:
        """Stato attuale delle entità, una per riga: '- entity_id: stato (dettagli)'.

        Senza `entity_ids` le include tutte, in ordine di entity_id. Le scene
        sono escluse: il loro stato è solo l'ora dell'ultima attivazione.
        """
        lines = []
        for entity_id in sorted(self.entities if entity_ids is None else entity_ids):
            entity = self.entities.get(entity_id)
            if entity is None or entity.domain in _STATELESS_DOMAINS:
                continue
            state = _clip(entity.state, _MAX_STATE_LENGTH)
            unit = entity.attributes.get("unit_of_measurement")
            if unit and entity.state not in _NO_VALUE:
                state += f" {unit}"
            details = _state_details(entity)
            lines.append(
                f"- {entity_id}: {state}" + (f" ({', '.join(details)})" if details else "")
            )
        return "\n".join(lines)

    def render_entity(self, entity: Entity) -> str:
        parts = [entity.entity_id, entity.name]
        if entity.aliases:
            parts.append("alias: " + ", ".join(entity.aliases))
        if entity.device_class:
            parts.append(f"tipo: {entity.device_class}")
        actions = [s.service for s in self.actions_for(entity)]
        if actions:
            parts.append("azioni: " + ", ".join(actions))
        return "- " + " | ".join(parts)

    def _search_words(self, entity: Entity) -> set[str]:
        area = self.area_of(entity)
        floor = self.floor_of(area)
        texts: list[str] = [entity.name, *entity.aliases, entity.entity_id.split(".", 1)[1]]
        if area:
            texts += [area.name, *area.aliases]
        if floor:
            texts += [floor.name, *floor.aliases]
        texts.append(_vocabulary(entity))
        return _words(*texts)

    def _floor_sort_key(self, floor_id: str | None) -> tuple[bool, int, str]:
        floor = self.floors.get(floor_id) if floor_id else None
        if floor is None:
            return (True, 0, "")
        return (False, floor.level if floor.level is not None else 0, _normalize(floor.name))

    def _area_sort_key(self, area_id: str | None) -> tuple[bool, str]:
        area = self.areas.get(area_id) if area_id else None
        return (area is None, _normalize(area.name) if area else "")


def build_catalog(raw: RawHAData) -> Catalog:
    floors = {
        f["floor_id"]: Floor(f["floor_id"], f["name"], f.get("level"), _aliases(f.get("aliases")))
        for f in raw.floors
    }
    areas = {
        a["area_id"]: Area(a["area_id"], a["name"], a.get("floor_id"), _aliases(a.get("aliases")))
        for a in raw.areas
    }
    devices = {
        d["id"]: Device(
            d["id"],
            d.get("name_by_user") or d.get("name") or d["id"],
            d.get("area_id"),
            d.get("manufacturer"),
            d.get("model"),
        )
        for d in raw.devices
    }
    registry = {e["entity_id"]: e for e in raw.entity_registry}

    entities: dict[str, Entity] = {}
    for state in raw.states:
        entity_id = state["entity_id"]
        entry = registry.get(entity_id)
        if not _is_visible(entity_id, entry, raw.exposed):
            continue
        details = raw.entity_details.get(entity_id) or {}
        attributes = state.get("attributes", {})
        device_id = entry.get("device_id") if entry else None
        device = devices.get(device_id) if device_id else None
        # L'area impostata sull'entità vince su quella del dispositivo.
        area_id = (entry.get("area_id") if entry else None) or (device.area_id if device else None)
        raw_aliases = details.get("aliases")
        entities[entity_id] = Entity(
            entity_id=entity_id,
            name=attributes.get("friendly_name") or entity_id,
            aliases=_aliases(details.get("aliases")),
            area_id=area_id if area_id in areas else None,
            device_id=device_id,
            device_class=attributes.get("device_class")
            or details.get("device_class")
            or details.get("original_device_class"),
            supported_features=int(attributes.get("supported_features") or 0),
            state=state.get("state", "unknown"),
            attributes=attributes,
            # Tra gli alias, None sta per "il nome dell'entità".
            assist_name=None in raw_aliases if isinstance(raw_aliases, list) else None,
        )

    services = {
        domain: {name: _parse_service(domain, name, spec) for name, spec in specs.items()}
        for domain, specs in raw.services.items()
    }
    return Catalog(floors, areas, devices, entities, services)


def diff_catalogs(old: Catalog, new: Catalog) -> CatalogDiff:
    """Entità aggiunte, rimosse o cambiate (nome, alias, stanza, azioni)."""
    added = sorted(new.entities.keys() - old.entities.keys())
    removed = sorted(old.entities.keys() - new.entities.keys())
    changed = sorted(
        entity_id
        for entity_id in new.entities.keys() & old.entities.keys()
        if _static_description(new, entity_id) != _static_description(old, entity_id)
    )
    return CatalogDiff(tuple(added), tuple(removed), tuple(changed))


def _static_description(catalog: Catalog, entity_id: str) -> tuple[str, str | None]:
    entity = catalog.entities[entity_id]
    area = catalog.area_of(entity)
    return catalog.render_entity(entity), area.name if area else None


_MAX_OPTIONS = 10


def _describe_field(service_field: ServiceField) -> str:
    """'nome (obbligatorio, tipo)': il tipo viene dal selettore di HA."""
    selector = service_field.selector or {}
    kind, spec = next(iter(selector.items()), (None, None))
    spec = spec if isinstance(spec, Mapping) else {}
    if kind == "number":
        low, high = spec.get("min"), spec.get("max")
        unit = spec.get("unit_of_measurement")
        kind = "numero" + (f" {low:g}–{high:g}" if low is not None and high is not None else "")
        kind += f" {unit}" if unit else ""
    elif kind == "boolean":
        kind = "vero/falso"
    elif kind == "select":
        options = [
            o.get("value") if isinstance(o, Mapping) else o for o in spec.get("options") or []
        ]
        shown = ", ".join(str(o) for o in options[:_MAX_OPTIONS])
        kind = f"uno tra {shown}" + (", …" if len(options) > _MAX_OPTIONS else "")
    elif kind == "state" and spec.get("attribute"):
        kind = f"uno tra i valori di {spec['attribute']} dell'entità"
    elif kind == "text":
        kind = "testo"
    details = (["obbligatorio"] if service_field.required else []) + ([kind] if kind else [])
    return service_field.name + (f" ({', '.join(details)})" if details else "")


_STATELESS_DOMAINS = frozenset({"scene", "button", "input_button"})
_NO_VALUE = frozenset({"unknown", "unavailable"})
# Uno stato più lungo di così è quasi certamente testo libero: si tronca.
_MAX_STATE_LENGTH = 80


def _state_details(entity: Entity) -> list[str]:
    """Gli attributi che servono per rispondere sullo stato, in forma leggibile."""
    if entity.state in _NO_VALUE:
        return []
    attributes = entity.attributes

    def number(name: str) -> float | None:
        value = attributes.get(name)
        return value if isinstance(value, int | float) and not isinstance(value, bool) else None

    details = []
    domain = entity.domain
    if domain == "light" and entity.state == "on" and (brightness := number("brightness")):
        details.append(f"luminosità {round(brightness * 100 / 255)}%")
    elif domain == "cover" and (position := number("current_position")) is not None:
        details.append(f"posizione {position:g}%")
    elif domain in ("climate", "water_heater"):
        if (target := number("temperature")) is not None:
            details.append(f"temperatura impostata {target:g}")
        if (current := number("current_temperature")) is not None:
            details.append(f"misurata {current:g}")
        if isinstance(modes := attributes.get("hvac_modes"), list) and modes:
            details.append("modalità possibili " + "/".join(str(m) for m in modes))
    elif domain == "media_player" and (volume := number("volume_level")) is not None:
        details.append(f"volume {round(volume * 100)}%")
    elif domain == "fan" and (speed := number("percentage")) is not None:
        details.append(f"velocità {speed:g}%")
    return details


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _is_visible(entity_id: str, entry: Mapping[str, Any] | None, exposed: set[str] | None) -> bool:
    if entry is not None and entry.get("disabled_by") is not None:
        return False
    if exposed is not None:
        return entity_id in exposed
    # Senza la lista di Assist nascondiamo ciò che HA nasconde all'utente.
    if entry is None:
        return True
    return entry.get("hidden_by") is None and entry.get("entity_category") is None


def _parse_service(domain: str, service: str, spec: Mapping[str, Any]) -> Service:
    target = spec.get("target")
    filters: tuple[TargetFilter, ...] = ()
    if target is not None:
        entity_filters = target.get("entity") or []
        if isinstance(entity_filters, Mapping):
            entity_filters = [entity_filters]
        filters = tuple(_parse_target_filter(f) for f in entity_filters)
    return Service(
        domain=domain,
        service=service,
        name=spec.get("name") or "",
        description=spec.get("description") or "",
        fields=tuple(_flatten_fields(spec.get("fields") or {})),
        targets_entities=target is not None,
        target_filters=filters,
    )


def _parse_target_filter(spec: Mapping[str, Any]) -> TargetFilter:
    domains = spec.get("domain")
    if isinstance(domains, str):
        domains = [domains]
    # HA risolve già i nomi delle feature in interi; ciò che non lo è viene ignorato.
    masks = tuple(m for m in spec.get("supported_features") or [] if isinstance(m, int))
    return TargetFilter(frozenset(domains) if domains else None, masks)


def _flatten_fields(fields: Mapping[str, Any]) -> Iterator[ServiceField]:
    for name, spec in fields.items():
        # Le sezioni (es. "advanced_fields") raggruppano altri campi.
        if "fields" in spec and "selector" not in spec:
            yield from _flatten_fields(spec["fields"])
            continue
        yield ServiceField(
            name=name,
            required=bool(spec.get("required")),
            selector=spec.get("selector") or {},
            description=spec.get("description") or "",
        )


def _aliases(values: Iterable[str | None] | None) -> tuple[str, ...]:
    # HA usa None per indicare "il nome dell'entità" tra gli alias.
    return tuple(v for v in values or () if isinstance(v, str) and v.strip())


def _with_aliases(name: str, aliases: tuple[str, ...]) -> str:
    return f"{name} (alias: {', '.join(aliases)})" if aliases else name


# Parole italiane con cui ci si riferisce ai vari tipi di entità. La chiave
# "dominio.device_class" vince su "dominio": un portone del garage non è una
# tapparella, anche se in HA entrambi sono `cover`.
_VOCABULARY: dict[str, str] = {
    "alarm_control_panel": "allarme antifurto",
    "climate": "clima termostato riscaldamento condizionatore",
    "cover": "tapparella persiana tenda serranda",
    "cover.awning": "tenda",
    "cover.blind": "tapparella persiana veneziana",
    "cover.curtain": "tenda",
    "cover.door": "porta",
    "cover.garage": "garage basculante portone",
    "cover.gate": "cancello",
    "cover.shutter": "tapparella persiana serranda",
    "cover.window": "finestra",
    "fan": "ventilatore",
    "light": "luce lampada lampadario",
    "lock": "serratura porta",
    "media_player": "tv televisore musica",
    "scene": "scena",
    "sensor.humidity": "umidità",
    "sensor.temperature": "temperatura",
    "switch": "presa interruttore",
    "vacuum": "aspirapolvere robot",
    "water_heater": "scaldabagno boiler",
}

_STOPWORDS = frozenset(
    "il lo la i gli le l un uno una di del dello della dei degli delle d da dal dalla dai "
    "in nel nello nella nei negli nelle con su sul sulla per a al allo alla ai agli alle "
    "e ed tutto tutta tutti tutte".split()
)


def _vocabulary(entity: Entity) -> str:
    specific = f"{entity.domain}.{entity.device_class}" if entity.device_class else None
    if specific and specific in _VOCABULARY:
        return _VOCABULARY[specific]
    return _VOCABULARY.get(entity.domain, "")


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(re.split(r"[^a-z0-9]+", without_accents)).strip()


def _words(*texts: str) -> set[str]:
    return {w for text in texts for w in _normalize(text).split()}


def _tokens(text: str) -> list[str]:
    return [w for w in _normalize(text).split() if w not in _STOPWORDS]


def _similar(a: str, b: str) -> bool:
    """Uguali o diverse solo nella desinenza: luce/luci, tapparella/tapparelle, armadio/armadi."""
    if a == b:
        return True
    shortest = min(len(a), len(b))
    if shortest < 4 or abs(len(a) - len(b)) > 1:
        return False
    return a[: shortest - 1] == b[: shortest - 1]


def _all_match(tokens: list[str], words: set[str]) -> bool:
    return all(any(_similar(t, w) for w in words) for t in tokens)
