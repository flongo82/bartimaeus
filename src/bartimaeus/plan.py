"""Il piano: l'elenco di azioni su Home Assistant che Bartimaeus propone.

Un piano arriva dall'agente (o, in futuro, dalla corsia veloce) e non viene
mai eseguito così com'è: prima lo si valida contro il catalogo, poi lo
giudica la policy. Anche la frase con cui lo si descrive all'utente è
costruita qui, dal piano validato, e non dal testo dell'LLM: ciò che
l'utente conferma è esattamente ciò che verrà eseguito.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from bartimaeus.ha.catalog import Catalog, Entity, Service


@dataclass(frozen=True)
class Action:
    domain: str
    service: str
    entity_ids: tuple[str, ...]
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Plan:
    actions: tuple[Action, ...]
    # Ciò che chi ha proposto il piano ha dovuto indovinare.
    assumptions: tuple[str, ...] = ()
    source: str = "agente"

    @property
    def entity_ids(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for action in self.actions:
            seen.update(dict.fromkeys(action.entity_ids))
        return tuple(seen)


class PlanError(ValueError):
    """Il piano non è nel formato atteso."""


def plan_from_tool_input(data: Mapping[str, Any], *, source: str = "agente") -> Plan:
    """Costruisce un piano dagli argomenti dello strumento `proponi_piano`."""
    try:
        actions = tuple(
            Action(
                domain=str(item["dominio"]),
                service=str(item["servizio"]),
                entity_ids=tuple(dict.fromkeys(str(e) for e in item["entita"])),
                data={str(p["nome"]): p["valore"] for p in item.get("parametri") or []},
            )
            for item in data["azioni"]
        )
        assumptions = tuple(str(a) for a in data.get("assunzioni") or [] if str(a).strip())
    except (KeyError, TypeError) as err:
        raise PlanError(f"piano malformato: {err!r}") from err
    return Plan(actions, assumptions, source)


def validate_plan(plan: Plan, catalog: Catalog) -> list[str]:
    """Problemi del piano rispetto al catalogo; lista vuota se è valido."""
    if not plan.actions:
        return ["il piano non contiene azioni"]
    problems: list[str] = []
    for action in plan.actions:
        problems += _validate_action(action, catalog)
    return problems


def _validate_action(action: Action, catalog: Catalog) -> list[str]:
    label = f"{action.domain}.{action.service}"
    service = catalog.services.get(action.domain, {}).get(action.service)
    if service is None:
        return [f"il servizio {label} non esiste"]
    if not action.entity_ids:
        return [f"{label}: nessuna entità indicata"]

    problems: list[str] = []
    entities: list[Entity] = []
    for entity_id in action.entity_ids:
        entity = catalog.entities.get(entity_id)
        if entity is None:
            problems.append(f"{label}: l'entità {entity_id} non esiste o non è visibile")
        elif not service.applies_to(entity):
            problems.append(f"{label}: l'entità {entity_id} non supporta questa azione")
        else:
            entities.append(entity)
    return problems + _validate_data(label, service, action.data, entities)


def _validate_data(
    label: str, service: Service, data: Mapping[str, Any], entities: Sequence[Entity]
) -> list[str]:
    fields = {f.name: f for f in service.fields}
    problems = [f"{label}: il parametro {name!r} non esiste" for name in data if name not in fields]
    problems += [
        f"{label}: manca il parametro obbligatorio {f.name!r}"
        for f in service.fields
        if f.required and f.name not in data
    ]
    for name, value in data.items():
        if name in fields:
            problems += _validate_value(label, name, value, fields[name].selector, entities)
    return problems


def _validate_value(
    label: str,
    name: str,
    value: Any,
    selector: Mapping[str, Any],
    entities: Sequence[Entity],
) -> list[str]:
    if "number" in selector:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return [f"{label}: {name!r} deve essere un numero"]
        spec = selector["number"] or {}
        low, high = spec.get("min"), spec.get("max")
        if (low is not None and value < low) or (high is not None and value > high):
            return [f"{label}: {name!r}={value} è fuori dall'intervallo {low}–{high}"]
    elif "boolean" in selector:
        if not isinstance(value, bool):
            return [f"{label}: {name!r} deve essere vero o falso"]
    elif "state" in selector:
        # Es. hvac_mode: il valore deve essere tra quelli offerti dall'entità.
        attribute = (selector["state"] or {}).get("attribute")
        for entity in entities:
            allowed = entity.attributes.get(attribute) if attribute else None
            if isinstance(allowed, list) and value not in allowed:
                return [f"{label}: {name!r}={value!r} non è tra {allowed} per {entity.entity_id}"]
    return []


# Verbi con cui descrivere le azioni all'utente. Le chiavi "dominio.servizio"
# vincono su quelle col solo servizio; i segnaposto vengono dai parametri.
_VERBS: dict[str, str] = {
    "turn_on": "accendo",
    "turn_off": "spengo",
    "toggle": "inverto",
    "open_cover": "apro",
    "close_cover": "chiudo",
    "stop_cover": "fermo",
    "set_cover_position": "porto al {position}%",
    "set_temperature": "imposto a {temperature} gradi",
    "set_hvac_mode": "imposto in modalità {hvac_mode}",
    "volume_set": "imposto il volume a {volume_level}",
    "lock.lock": "chiudo a chiave",
    "lock.unlock": "sblocco",
    "lock.open": "apro",
    "alarm_control_panel.alarm_disarm": "disattivo",
    "valve.open_valve": "apro",
    "valve.close_valve": "chiudo",
}

_MAX_NAMES = 4


def describe_plan(plan: Plan, catalog: Catalog) -> str:
    """Frase che descrive il piano, es. 'Chiudo Tapparella soggiorno e Tapparella cucina'."""
    parts = [_describe_action(action, catalog) for action in plan.actions]
    text = "; ".join(parts)
    return text[:1].upper() + text[1:]


def _describe_action(action: Action, catalog: Catalog) -> str:
    template = _VERBS.get(f"{action.domain}.{action.service}") or _VERBS.get(action.service)
    try:
        verb = template.format(**action.data) if template else None
    except (KeyError, IndexError, ValueError):
        verb = None
    if verb is None:
        details = ", ".join(f"{k}={v}" for k, v in action.data.items())
        verb = (
            f"eseguo {action.domain}.{action.service}"
            + (f" ({details})" if details else "")
            + " su"
        )
    names = [catalog.entities[e].name if e in catalog.entities else e for e in action.entity_ids]
    return f"{verb} {_join_names(names)}"


def _join_names(names: list[str]) -> str:
    if len(names) > _MAX_NAMES:
        shown = names[: _MAX_NAMES - 1]
        return f"{', '.join(shown)} e altre {len(names) - len(shown)}"
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} e {names[-1]}"
