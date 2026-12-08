"""Il piano: l'elenco di azioni su Home Assistant che Bartimaeus propone.

Un piano arriva dall'agente o dalla corsia veloce, e non viene
mai eseguito così com'è: prima lo si valida contro il catalogo, poi lo
giudica la policy. Anche la frase con cui lo si descrive all'utente è
costruita qui, dal piano validato, e non dal testo dell'LLM: ciò che
l'utente conferma è esattamente ciò che verrà eseguito.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from string import Formatter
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


# Frasi con cui descrivere le azioni all'utente: la prima per proporle, la
# seconda a cose fatte. Le chiavi "dominio.servizio" vincono su quelle col
# solo servizio, e una chiave con i parametri ("servizio+parametro") vince su
# quella senza. {nomi} sono i dispositivi, gli altri segnaposto i parametri;
# {al_x} è il numero x con l'articolo ("al 40", "all'80"). I parametri che la
# frase non nomina vengono elencati dopo: l'utente conferma tutto ciò che
# verrà eseguito, non solo ciò che la frase sa dire.
_PHRASES: dict[str, tuple[str, str]] = {
    "turn_on": ("accendo {nomi}", "ho acceso {nomi}"),
    "light.turn_on+brightness_pct": (
        "accendo {nomi} {al_brightness_pct}%",
        "ho acceso {nomi} {al_brightness_pct}%",
    ),
    "turn_off": ("spengo {nomi}", "ho spento {nomi}"),
    "toggle": ("inverto {nomi}", "ho invertito {nomi}"),
    "open_cover": ("apro {nomi}", "ho aperto {nomi}"),
    "close_cover": ("chiudo {nomi}", "ho chiuso {nomi}"),
    "stop_cover": ("fermo {nomi}", "ho fermato {nomi}"),
    "set_cover_position": ("porto {nomi} {al_position}%", "ho portato {nomi} {al_position}%"),
    "set_temperature": (
        "imposto {nomi} a {temperature} gradi",
        "ho impostato {nomi} a {temperature} gradi",
    ),
    "set_temperature+hvac_mode+temperature": (
        "imposto {nomi} a {temperature} gradi in modalità {hvac_mode}",
        "ho impostato {nomi} a {temperature} gradi in modalità {hvac_mode}",
    ),
    "set_hvac_mode": (
        "imposto {nomi} in modalità {hvac_mode}",
        "ho impostato {nomi} in modalità {hvac_mode}",
    ),
    "volume_set": (
        "imposto il volume di {nomi} a {volume_level}",
        "ho impostato il volume di {nomi} a {volume_level}",
    ),
    "scene.turn_on": ("attivo {nomi}", "ho attivato {nomi}"),
    "lock.lock": ("chiudo a chiave {nomi}", "ho chiuso a chiave {nomi}"),
    "lock.unlock": ("sblocco {nomi}", "ho sbloccato {nomi}"),
    "lock.open": ("apro {nomi}", "ho aperto {nomi}"),
    "alarm_control_panel.alarm_arm_home": ("inserisco {nomi}", "ho inserito {nomi}"),
    "alarm_control_panel.alarm_arm_away": ("inserisco {nomi}", "ho inserito {nomi}"),
    "alarm_control_panel.alarm_arm_night": ("inserisco {nomi}", "ho inserito {nomi}"),
    "alarm_control_panel.alarm_disarm": ("disattivo {nomi}", "ho disattivato {nomi}"),
    "valve.open_valve": ("apro {nomi}", "ho aperto {nomi}"),
    "valve.close_valve": ("chiudo {nomi}", "ho chiuso {nomi}"),
}

# Per alcuni domini il nome da solo non basta: "attivo la scena Buonanotte".
_NOUNS: dict[str, tuple[str, str]] = {"scene": ("la scena", "le scene")}

_MAX_NAMES = 4


def describe_plan(plan: Plan, catalog: Catalog, *, done: bool = False) -> str:
    """Frase che descrive il piano, es. 'Chiudo Tapparella soggiorno e Tapparella cucina'.

    Con `done=True` la stessa frase al passato: 'Ho chiuso ...'.
    """
    parts = [_describe_action(action, catalog, done) for action in plan.actions]
    text = "; ".join(parts)
    return text[:1].upper() + text[1:]


def _describe_action(action: Action, catalog: Catalog, done: bool) -> str:
    names = [catalog.entities[e].name if e in catalog.entities else e for e in action.entity_ids]
    targets = join_names(names)
    if action.domain in _NOUNS:
        singular, plural = _NOUNS[action.domain]
        targets = f"{singular if len(names) == 1 else plural} {targets}"
    phrases = _phrases_for(action)
    if phrases is not None:
        template = phrases[1 if done else 0]
        data = {name: _spoken(value) for name, value in action.data.items()}
        for name, value in action.data.items():
            if _is_number(value):
                data[f"al_{name}"] = _al(value)
        try:
            text = template.format(**data, nomi=targets)
        except (KeyError, IndexError, ValueError, TypeError):
            pass
        else:
            used = {f.removeprefix("al_") for _, f, _, _ in Formatter().parse(template) if f}
            unsaid = [_say_parameter(k, v) for k, v in action.data.items() if k not in used]
            return text + (f" ({', '.join(unsaid)})" if unsaid else "")
    details = ", ".join(f"{k}={v}" for k, v in action.data.items())
    verb = "ho eseguito" if done else "eseguo"
    return (
        f"{verb} {action.domain}.{action.service}"
        + (f" ({details})" if details else "")
        + f" su {targets}"
    )


def _phrases_for(action: Action) -> tuple[str, str] | None:
    """La frase che dice più parametri dell'azione; a parità, quella del dominio."""
    best: tuple[tuple[int, bool], tuple[str, str]] | None = None
    for key, phrases in _PHRASES.items():
        base, *params = key.split("+")
        if base not in (f"{action.domain}.{action.service}", action.service):
            continue
        if not set(params) <= set(action.data):
            continue
        score = (len(params), base != action.service)
        if best is None or score > best[0]:
            best = (score, phrases)
    return best[1] if best else None


def _say_parameter(name: str, value: Any) -> str:
    # Un codice non si ripete ad alta voce.
    return "con il codice" if name == "code" else f"{name} {_spoken(value)}"


def _spoken(value: Any) -> Any:
    """Un numero come si dice: 21.0 diventa 21, 20.5 diventa 20,5."""
    if not isinstance(value, float):
        return value
    if value.is_integer():
        return int(value)
    return f"{value:g}".replace(".", ",")


def _al(number: float) -> str:
    """Il numero con l'articolo giusto: 'al 30', 'all'80', 'allo 0'."""
    if number == 0:
        return "allo 0"
    whole = int(number)
    # Uno, otto, undici, ottanta...: comincia per vocale.
    vowel = whole in (1, 8, 11) or 80 <= whole <= 89
    article = "all'" if vowel else "al "
    return f"{article}{_spoken(number)}"


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def join_names(names: list[str]) -> str:
    """'A', 'A e B', 'A, B e C'; oltre quattro nomi 'A, B, C e altre N'."""
    if len(names) > _MAX_NAMES:
        shown = names[: _MAX_NAMES - 1]
        return f"{', '.join(shown)} e altre {len(names) - len(shown)}"
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} e {names[-1]}"
