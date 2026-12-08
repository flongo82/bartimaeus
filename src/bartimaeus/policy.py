"""Policy di sicurezza: decide se un piano si esegue, va confermato o è vietato.

È codice deterministico, configurato da un file TOML (vedi
`data/policy.toml`). Nessuna informazione proveniente dall'LLM può ridurre
il livello di prudenza: le ipotesi dichiarate nel piano possono solo
alzarlo, e per le azioni rosse lo portano al divieto: su ciò che è delicato
Bartimaeus non va a intuito.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
from enum import IntEnum, StrEnum
from importlib.resources import files
from pathlib import Path
from typing import Any

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.plan import Action, Plan, join_names


class Risk(IntEnum):
    GREEN = 0
    YELLOW = 1
    RED = 2

    @property
    def label(self) -> str:
        return _RISK_LABELS[self]


_RISK_LABELS = {Risk.GREEN: "verde", Risk.YELLOW: "giallo", Risk.RED: "rosso"}
_RISK_BY_LABEL = {label: risk for risk, label in _RISK_LABELS.items()}


class Outcome(StrEnum):
    EXECUTE = "esegui"
    CONFIRM = "conferma"
    CONFIRM_SECOND_FACTOR = "conferma_secondo_fattore"
    DENY = "nega"


class PolicyConfigError(ValueError):
    """File di policy non valido."""


@dataclass(frozen=True)
class Role:
    name: str
    max_risk: Risk
    denied_domains: frozenset[str] = frozenset()


@dataclass(frozen=True)
class QuietHours:
    """Fascia oraria in cui alcuni domini (es. altoparlanti) chiedono conferma."""

    start: time
    end: time
    domains: frozenset[str]

    def contains(self, now: time) -> bool:
        if self.start <= self.end:
            return self.start <= now < self.end
        # A cavallo della mezzanotte, es. 22:30–07:00.
        return now >= self.start or now < self.end


@dataclass(frozen=True)
class PolicyConfig:
    # Chiavi "dominio" o "dominio.device_class".
    domain_risk: Mapping[str, Risk]
    # Chiavi "dominio.servizio": il rischio dipende anche dalla direzione
    # (chiudere a chiave non è come sbloccare).
    service_risk: Mapping[str, Risk] = field(default_factory=dict)
    entity_risk: Mapping[str, Risk] = field(default_factory=dict)
    limits: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    quiet_hours: QuietHours | None = None
    roles: Mapping[str, Role] = field(default_factory=dict)
    default_role: str = "ospite"
    always_confirm: bool = True
    max_entities_without_confirm: int = 3
    # Oltre questo numero di entità il comando viene rifiutato.
    max_entities: int = 30
    # Se False, un piano con ipotesi non può contenere azioni rosse.
    red_with_assumptions: bool = False

    def role(self, name: str | None) -> Role:
        """Il ruolo richiesto; se sconosciuto, quello predefinito (il più prudente)."""
        if name is not None and name in self.roles:
            return self.roles[name]
        return self.roles[self.default_role]


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    risk: Risk
    reasons: tuple[str, ...]


def evaluate(
    plan: Plan,
    catalog: Catalog,
    config: PolicyConfig,
    role_name: str | None,
    *,
    now: time | None = None,
) -> Decision:
    """Giudica un piano già validato contro il catalogo; `now` serve per gli orari silenziosi."""
    role = config.role(role_name)
    risk = Risk.GREEN
    # Regola che alza il rischio -> entità a cui si applica, per raggrupparle:
    # "Tapparella cucina e Tapparella camera: dominio cover".
    by_rule: dict[str, list[str]] = {}
    other_reasons: list[str] = []
    red_names: list[str] = []

    def raise_to(level: Risk, why: str) -> None:
        nonlocal risk
        risk = max(risk, level)
        other_reasons.append(why)

    for action in plan.actions:
        for entity_id in action.entity_ids:
            entity = catalog.entities[entity_id]
            level, rule = _action_risk(entity, action.service, catalog, config)
            if level > Risk.GREEN:
                risk = max(risk, level)
                by_rule.setdefault(rule, []).append(entity.name)
            if level is Risk.RED:
                red_names.append(entity.name)
        for why in _out_of_limits(action, config):
            raise_to(Risk.YELLOW, why)
        quiet = config.quiet_hours
        if now is not None and quiet and action.domain in quiet.domains and quiet.contains(now):
            raise_to(Risk.YELLOW, f"{action.domain} in orario silenzioso")

    count = len(plan.entity_ids)
    if count > config.max_entities_without_confirm:
        raise_to(Risk.YELLOW, f"coinvolge {count} dispositivi")
    if plan.assumptions:
        raise_to(Risk.YELLOW, "ho dovuto fare delle ipotesi: " + "; ".join(plan.assumptions))
    reasons = [
        f"{join_names(list(dict.fromkeys(names)))}: {rule}" for rule, names in by_rule.items()
    ] + other_reasons

    denial = None
    if count > config.max_entities:
        denial = f"coinvolge {count} dispositivi, il massimo per un comando è {config.max_entities}"
    elif denied := sorted({a.domain for a in plan.actions} & role.denied_domains):
        denial = f"il ruolo {role.name!r} non può usare: {', '.join(denied)}"
    elif risk > role.max_risk:
        denial = f"il ruolo {role.name!r} arriva al massimo al livello {role.max_risk.label}"
    elif red_names and plan.assumptions and not config.red_with_assumptions:
        names = join_names(list(dict.fromkeys(red_names)))
        denial = f"su un'azione delicata ({names}) non vado a intuito, chiedimelo in modo esplicito"
    if denial is not None:
        return Decision(Outcome.DENY, risk, tuple(dict.fromkeys([denial, *reasons])))

    if risk is Risk.RED:
        outcome = Outcome.CONFIRM_SECOND_FACTOR
    elif risk is Risk.YELLOW or config.always_confirm:
        outcome = Outcome.CONFIRM
    else:
        outcome = Outcome.EXECUTE
    return Decision(outcome, risk, tuple(dict.fromkeys(reasons)))


def entity_risk(entity: Entity, catalog: Catalog, config: PolicyConfig) -> tuple[Risk, str]:
    """Il rischio di un dispositivo in sé, a prescindere dall'azione, con la regola che lo dà."""
    return _action_risk(entity, None, catalog, config)


def _action_risk(
    entity: Entity,
    service: str | None,
    catalog: Catalog,
    config: PolicyConfig,
    *,
    inside_scene: bool = False,
) -> tuple[Risk, str]:
    """Rischio di un'azione su un'entità, con la regola che lo determina.

    Precedenza: eccezione per l'entità, poi tipo (`device_class`), poi
    servizio, poi dominio. Così una regola sul servizio (es. "chiudere le
    tapparelle è verde") non rende verde anche il portone del garage.
    """
    if entity.entity_id in config.entity_risk:
        risk = config.entity_risk[entity.entity_id]
        return risk, f"livello {risk.label} (impostato per questa entità)"
    if entity.device_class:
        key = f"{entity.domain}.{entity.device_class}"
        if key in config.domain_risk:
            return config.domain_risk[key], f"tipo {key}"
    if service is not None:
        key = f"{entity.domain}.{service}"
        if key in config.service_risk:
            return config.service_risk[key], f"azione {key}"
    if entity.domain == "scene" and not inside_scene:
        return _scene_risk(entity, catalog, config)
    if entity.domain in config.domain_risk:
        return config.domain_risk[entity.domain], f"dominio {entity.domain}"
    return Risk.RED, f"dominio {entity.domain} non classificato"


def _scene_risk(scene: Entity, catalog: Catalog, config: PolicyConfig) -> tuple[Risk, str]:
    """Una scena vale quanto il più rischioso dei dispositivi che comanda."""
    worst = config.domain_risk.get("scene", Risk.RED)
    why = "dominio scene"
    members = scene.attributes.get("entity_id")
    if not isinstance(members, list):
        return Risk.RED, "non so quali dispositivi comanda"
    for member_id in members:
        member = catalog.entities.get(member_id)
        if member is None:
            return Risk.RED, f"comanda {member_id}, che Bartimaeus non vede"
        # Il servizio è sconosciuto (la scena imposta stati): conta il tipo.
        level, _ = _action_risk(member, None, catalog, config, inside_scene=True)
        if level > worst:
            worst, why = level, f"comanda {member.name} (livello {level.label})"
    return worst, why


def _out_of_limits(action: Action, config: PolicyConfig) -> list[str]:
    reasons = []
    for name, value in action.data.items():
        limits = config.limits.get(f"{action.domain}.{action.service}.{name}")
        if limits is None or isinstance(value, bool) or not isinstance(value, int | float):
            continue
        low, high = limits
        if not low <= value <= high:
            reasons.append(f"{name}={value} è fuori dall'intervallo abituale {low}–{high}")
    return reasons


def default_policy_text() -> str:
    return files("bartimaeus").joinpath("data/policy.toml").read_text(encoding="utf-8")


def load_policy(path: Path | None = None) -> PolicyConfig:
    """Carica la policy dal file indicato, o quella predefinita."""
    try:
        text = path.read_text(encoding="utf-8") if path else default_policy_text()
    except OSError as err:
        raise PolicyConfigError(f"Impossibile leggere la policy {path}: {err}") from err
    try:
        return parse_policy(tomllib.loads(text))
    except tomllib.TOMLDecodeError as err:
        raise PolicyConfigError(f"Policy {path or 'predefinita'} non valida: {err}") from err


def parse_policy(data: Mapping[str, Any]) -> PolicyConfig:
    risk_section = data.get("rischio", {})
    roles = {
        name: Role(
            name=name,
            max_risk=_risk(spec.get("rischio_massimo"), f"ruoli.{name}.rischio_massimo"),
            denied_domains=frozenset(spec.get("domini_vietati", [])),
        )
        for name, spec in data.get("ruoli", {}).items()
    }
    default_role = data.get("ruolo_predefinito", "ospite")
    if default_role not in roles:
        raise PolicyConfigError(f"Il ruolo predefinito {default_role!r} non è definito in [ruoli]")
    limits: dict[str, tuple[float, float]] = {}
    for key, value in data.get("limiti", {}).items():
        if not (isinstance(value, list) and len(value) == 2 and value[0] <= value[1]):
            raise PolicyConfigError(f"limiti.{key} deve essere [minimo, massimo]")
        limits[key] = (value[0], value[1])
    return PolicyConfig(
        domain_risk=_risk_table(risk_section, "domini"),
        service_risk=_risk_table(risk_section, "servizi"),
        entity_risk=_risk_table(risk_section, "entita"),
        limits=limits,
        quiet_hours=_quiet_hours(data.get("orari_silenziosi")),
        roles=roles,
        default_role=default_role,
        always_confirm=bool(data.get("conferma_sempre", True)),
        max_entities_without_confirm=int(data.get("max_entita_senza_conferma", 3)),
        max_entities=int(data.get("max_entita_per_comando", 30)),
        red_with_assumptions=bool(data.get("rosso_con_ipotesi", False)),
    )


def _risk_table(section: Mapping[str, Any], name: str) -> dict[str, Risk]:
    return {k: _risk(v, f"rischio.{name}.{k}") for k, v in section.get(name, {}).items()}


def _quiet_hours(spec: Mapping[str, Any] | None) -> QuietHours | None:
    if not spec:
        return None
    try:
        start, end = (
            value if isinstance(value, time) else time.fromisoformat(str(value))
            for value in (spec["inizio"], spec["fine"])
        )
    except (KeyError, ValueError) as err:
        raise PolicyConfigError(
            'orari_silenziosi richiede inizio e fine nel formato "HH:MM"'
        ) from err
    return QuietHours(start, end, frozenset(spec.get("domini", [])))


def _risk(value: Any, where: str) -> Risk:
    if value not in _RISK_BY_LABEL:
        raise PolicyConfigError(f"{where}: {value!r} non è tra verde, giallo, rosso")
    return _RISK_BY_LABEL[value]
