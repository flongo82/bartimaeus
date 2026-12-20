"""Safety policy: decides whether a plan runs, needs confirmation or is denied.

It is deterministic code, configured by a TOML file (see `data/policy.toml`).
Nothing coming from the LLM can lower the level of caution: the assumptions
declared in a plan can only raise it, and for red actions they turn it into
a denial. On sensitive things Bartimaeus does not go by guesswork.
"""

from __future__ import annotations

import logging
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import time
from enum import IntEnum, StrEnum
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.plan import Action, Plan

if TYPE_CHECKING:
    from bartimaeus.languages import Language

_LOGGER = logging.getLogger(__name__)


class Risk(IntEnum):
    GREEN = 0
    YELLOW = 1
    RED = 2

    @property
    def label(self) -> str:
        """The name used in the policy file and in the logs: green, yellow, red."""
        return self.name.lower()


_RISK_BY_LABEL = {risk.label: risk for risk in Risk}


class Outcome(StrEnum):
    EXECUTE = "execute"
    CONFIRM = "confirm"
    CONFIRM_SECOND_FACTOR = "confirm_second_factor"
    DENY = "deny"


class PolicyConfigError(ValueError):
    """Invalid policy file."""


@dataclass(frozen=True)
class Rule:
    """Why a device has its risk level. The language pack says it (`Language.rule`).

    Kinds: "entity" (an exception for the entity), "type" (domain.device_class),
    "service" (domain.service), "domain", "unclassified" (a domain the policy
    does not list), and for scenes "scene_unknown" (members not listed),
    "scene_unseen" (a member Bartimaeus cannot see), "scene_member" (the
    riskiest member).
    """

    kind: str
    key: str = ""
    risk: Risk | None = None


@dataclass(frozen=True)
class Role:
    name: str
    max_risk: Risk
    denied_domains: frozenset[str] = frozenset()


@dataclass(frozen=True)
class QuietHours:
    """Time window in which some domains (e.g. speakers) need confirmation."""

    start: time
    end: time
    domains: frozenset[str]

    def contains(self, now: time) -> bool:
        if self.start <= self.end:
            return self.start <= now < self.end
        # Across midnight, e.g. 22:30–07:00.
        return now >= self.start or now < self.end


@dataclass(frozen=True)
class PolicyConfig:
    # Keys "domain" or "domain.device_class".
    domain_risk: Mapping[str, Risk]
    # Keys "domain.service": the risk also depends on the direction
    # (locking is not like unlocking).
    service_risk: Mapping[str, Risk] = field(default_factory=dict)
    entity_risk: Mapping[str, Risk] = field(default_factory=dict)
    limits: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    quiet_hours: QuietHours | None = None
    roles: Mapping[str, Role] = field(default_factory=dict)
    default_role: str = "guest"
    # Home Assistant user ID -> role name, for requests that come through HA.
    users: Mapping[str, str] = field(default_factory=dict)
    always_confirm: bool = True
    # "domain.service" keys that only stop something: green, and a plan made only
    # of them runs at once (see `evaluate`).
    stop_services: frozenset[str] = frozenset()
    max_entities_without_confirm: int = 3
    # Past this number of entities the command is denied.
    max_entities: int = 30
    # If False, a plan with assumptions cannot contain red actions.
    red_with_assumptions: bool = False

    def role(self, name: str | None) -> Role:
        """The requested role; if unknown, the default one (the most cautious)."""
        if name is not None and name in self.roles:
            return self.roles[name]
        return self.roles[self.default_role]

    def user_role(self, user_id: str | None) -> Role:
        """The role of a Home Assistant user ([users]); the default one if unknown."""
        return self.role(self.users.get(user_id) if user_id else None)


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    risk: Risk
    # In the user's language: the first one of a denial is said out loud.
    reasons: tuple[str, ...]
    # Sentences said with the question, before "Shall I go ahead?": what makes
    # the request unusual and the description does not tell (a value out of
    # its usual range, quiet hours).
    notices: tuple[str, ...] = ()


def evaluate(
    plan: Plan,
    catalog: Catalog,
    config: PolicyConfig,
    role_name: str | None,
    *,
    language: Language,
    now: time | None = None,
) -> Decision:
    """Judge a plan already validated against the catalog; `now` is for the quiet hours."""
    role = config.role(role_name)
    risk = Risk.GREEN
    # Rule that raises the risk -> entities it applies to, to group them:
    # "Kitchen blind and Bedroom blind: domain cover".
    by_rule: dict[str, list[str]] = {}
    other_reasons: list[str] = []
    notices: list[str] = []
    red_names: list[str] = []

    def raise_to(level: Risk, why: str) -> None:
        nonlocal risk
        risk = max(risk, level)
        other_reasons.append(why)

    # Stopping is never worth a question of its own: only what the device is
    # (a garage door) can still make it one.
    only_stops = bool(plan.actions) and all(
        f"{action.domain}.{action.service}" in config.stop_services for action in plan.actions
    )
    for action in plan.actions:
        for entity_id in action.entity_ids:
            entity = catalog.entities[entity_id]
            level, rule = _action_risk(entity, action.service, catalog, config)
            if level > Risk.GREEN:
                risk = max(risk, level)
                by_rule.setdefault(language.rule(rule), []).append(entity.name)
            if level is Risk.RED:
                red_names.append(entity.name)
        for name, value, low, high in _out_of_limits(action, config):
            raise_to(Risk.YELLOW, language.out_of_range(name, value, low, high))
            notices.append(language.out_of_range_notice(value, low, high))
        quiet = config.quiet_hours
        if (
            not only_stops
            and now is not None
            and quiet
            and action.domain in quiet.domains
            and quiet.contains(now)
        ):
            raise_to(Risk.YELLOW, language.quiet_hours(action.domain))
            notices.append(language.quiet_hours_notice)

    count = len(plan.entity_ids)
    if count > config.max_entities_without_confirm and not only_stops:
        raise_to(Risk.YELLOW, language.many_devices(count))
    if plan.assumptions and not only_stops:
        raise_to(Risk.YELLOW, language.assumptions(plan.assumptions))
    reasons = [
        f"{language.join_names(list(dict.fromkeys(names)))}: {rule}"
        for rule, names in by_rule.items()
    ] + other_reasons

    denial = None
    if count > config.max_entities:
        denial = language.too_many(count, config.max_entities)
    elif denied := sorted({a.domain for a in plan.actions} & role.denied_domains):
        denial = language.role_denied_domains(role.name, denied)
    elif risk > role.max_risk:
        denial = language.role_max_risk(role.name, role.max_risk)
    elif red_names and plan.assumptions and not config.red_with_assumptions:
        denial = language.no_guessing(list(dict.fromkeys(red_names)))
    if denial is not None:
        return Decision(Outcome.DENY, risk, tuple(dict.fromkeys([denial, *reasons])))

    if risk is Risk.RED:
        outcome = Outcome.CONFIRM_SECOND_FACTOR
    elif risk is Risk.YELLOW or (config.always_confirm and not only_stops):
        outcome = Outcome.CONFIRM
    else:
        outcome = Outcome.EXECUTE
    return Decision(outcome, risk, tuple(dict.fromkeys(reasons)), tuple(dict.fromkeys(notices)))


def entity_risk(entity: Entity, catalog: Catalog, config: PolicyConfig) -> tuple[Risk, Rule]:
    """The risk of a device in itself, whatever the action, with the rule that sets it."""
    return _action_risk(entity, None, catalog, config)


def _action_risk(
    entity: Entity,
    service: str | None,
    catalog: Catalog,
    config: PolicyConfig,
    *,
    inside_scene: bool = False,
) -> tuple[Risk, Rule]:
    """Risk of an action on an entity, with the rule that sets it.

    Precedence: exception for the entity, then type (`device_class`), then
    service, then domain. So a rule on a service (e.g. "closing the blinds
    is green") does not make the garage door green too.
    """
    if entity.entity_id in config.entity_risk:
        risk = config.entity_risk[entity.entity_id]
        return risk, Rule("entity", entity.entity_id, risk)
    if entity.device_class:
        key = f"{entity.domain}.{entity.device_class}"
        if key in config.domain_risk:
            return config.domain_risk[key], Rule("type", key)
    if service is not None:
        key = f"{entity.domain}.{service}"
        if key in config.stop_services:
            return Risk.GREEN, Rule("service", key)
        if key in config.service_risk:
            return config.service_risk[key], Rule("service", key)
    if entity.domain == "scene" and not inside_scene:
        return _scene_risk(entity, catalog, config)
    if entity.domain in config.domain_risk:
        return config.domain_risk[entity.domain], Rule("domain", entity.domain)
    return Risk.RED, Rule("unclassified", entity.domain)


def _scene_risk(scene: Entity, catalog: Catalog, config: PolicyConfig) -> tuple[Risk, Rule]:
    """A scene is as risky as the riskiest of the devices it controls."""
    worst = config.domain_risk.get("scene", Risk.RED)
    why = Rule("domain", "scene")
    members = scene.attributes.get("entity_id")
    if not isinstance(members, list):
        return Risk.RED, Rule("scene_unknown")
    for member_id in members:
        member = catalog.entities.get(member_id)
        if member is None:
            return Risk.RED, Rule("scene_unseen", str(member_id))
        # The service is unknown (the scene sets states): the type is what counts.
        level, _ = _action_risk(member, None, catalog, config, inside_scene=True)
        if level > worst:
            worst, why = level, Rule("scene_member", member.name, level)
    return worst, why


def _out_of_limits(
    action: Action, config: PolicyConfig
) -> list[tuple[str, int | float, float, float]]:
    """The parameters outside their limits: name, value, lowest, highest."""
    found = []
    for name, value in action.data.items():
        limits = config.limits.get(f"{action.domain}.{action.service}.{name}")
        if limits is None or isinstance(value, bool) or not isinstance(value, int | float):
            continue
        low, high = limits
        if not low <= value <= high:
            found.append((name, value, low, high))
    return found


def default_policy_text() -> str:
    return files("bartimaeus").joinpath("data/policy.toml").read_text(encoding="utf-8")


def load_policy(path: Path | None = None) -> PolicyConfig:
    """Load the policy from the given file, or the default one."""
    try:
        text = path.read_text(encoding="utf-8") if path else default_policy_text()
    except OSError as err:
        raise PolicyConfigError(f"Cannot read the policy {path}: {err}") from err
    try:
        return parse_policy(tomllib.loads(text))
    except tomllib.TOMLDecodeError as err:
        raise PolicyConfigError(f"Invalid policy {path or '(default)'}: {err}") from err


def with_users(policy: PolicyConfig, users: Mapping[str, str]) -> PolicyConfig:
    """The policy with these users' roles too: the ones `bartimaeus setup` agreed.

    The policy's own [users] table wins: a developer's hand-written role stays.
    """
    for user_id, role in users.items():
        if role not in policy.roles:
            raise PolicyConfigError(
                f"The saved role {role!r} of user {user_id} is not in the policy's [roles]: "
                "run `bartimaeus setup` again"
            )
    return replace(policy, users={**users, **policy.users})


def with_risks(policy: PolicyConfig, risks: Mapping[str, str]) -> PolicyConfig:
    """The policy with these devices' risk too: what the user told `bartimaeus setup`
    a device really is ("green", "yellow" or "red" by entity ID).

    The policy's own [risk.entities] wins: a developer's hand-written risk stays.
    """
    saved = {
        entity_id: _risk(label, f"saved risk of {entity_id}") for entity_id, label in risks.items()
    }
    return replace(policy, entity_risk={**saved, **policy.entity_risk})


class PolicySource:
    """The policy, read again when one of the files it comes from changes.

    `bartimaeus setup` saves roles and risks while the service runs, and may
    change a role on a later run: the service follows, without a restart.
    """

    def __init__(
        self, policy: PolicyConfig, read: Callable[[], PolicyConfig], files: Iterable[Path]
    ) -> None:
        self._policy = policy
        self._read = read
        self._files = tuple(files)
        self._stamp = self._stamps()

    def __call__(self) -> PolicyConfig:
        stamp = self._stamps()
        if stamp != self._stamp:
            # Taken before reading: a change made meanwhile is seen next time.
            self._stamp = stamp
            try:
                self._policy = self._read()
            except Exception as err:
                # Running on is safer than stopping: the policy read last stays.
                _LOGGER.error("The policy did not change, it cannot be read again: %s", err)
            else:
                _LOGGER.info("Policy read again: roles or risks changed")
        return self._policy

    def _stamps(self) -> tuple[tuple[int, int, int] | None, ...]:
        return tuple(_stamp(path) for path in self._files)


def _stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size, info.st_ino)


def parse_policy(data: Mapping[str, Any]) -> PolicyConfig:
    risk_section = data.get("risk", {})
    roles = {
        name: Role(
            name=name,
            max_risk=_risk(spec.get("max_risk"), f"roles.{name}.max_risk"),
            denied_domains=frozenset(spec.get("denied_domains", [])),
        )
        for name, spec in data.get("roles", {}).items()
    }
    default_role = data.get("default_role", "guest")
    if default_role not in roles:
        raise PolicyConfigError(f"The default role {default_role!r} is not defined in [roles]")
    users = data.get("users", {})
    for user_id, role in users.items():
        if role not in roles:
            raise PolicyConfigError(f"users.{user_id}: the role {role!r} is not defined in [roles]")
    limits: dict[str, tuple[float, float]] = {}
    for key, value in data.get("limits", {}).items():
        if not (isinstance(value, list) and len(value) == 2 and value[0] <= value[1]):
            raise PolicyConfigError(f"limits.{key} must be [minimum, maximum]")
        limits[key] = (value[0], value[1])
    return PolicyConfig(
        domain_risk=_risk_table(risk_section, "domains"),
        service_risk=_risk_table(risk_section, "services"),
        entity_risk=_risk_table(risk_section, "entities"),
        limits=limits,
        quiet_hours=_quiet_hours(data.get("quiet_hours")),
        roles=roles,
        default_role=default_role,
        users=dict(users),
        always_confirm=bool(data.get("always_confirm", True)),
        stop_services=_stop_services(data.get("stop_services", [])),
        max_entities_without_confirm=int(data.get("max_entities_without_confirm", 3)),
        max_entities=int(data.get("max_entities_per_command", 30)),
        red_with_assumptions=bool(data.get("red_with_assumptions", False)),
    )


def _stop_services(value: Any) -> frozenset[str]:
    if not isinstance(value, list) or not all(
        isinstance(key, str) and key.count(".") == 1 and all(key.split(".")) for key in value
    ):
        raise PolicyConfigError('stop_services must be a list of "domain.service"')
    return frozenset(value)


def _risk_table(section: Mapping[str, Any], name: str) -> dict[str, Risk]:
    return {k: _risk(v, f"risk.{name}.{k}") for k, v in section.get(name, {}).items()}


def _quiet_hours(spec: Mapping[str, Any] | None) -> QuietHours | None:
    if not spec:
        return None
    try:
        start, end = (
            value if isinstance(value, time) else time.fromisoformat(str(value))
            for value in (spec["start"], spec["end"])
        )
    except (KeyError, ValueError) as err:
        raise PolicyConfigError('quiet_hours needs start and end in the "HH:MM" format') from err
    return QuietHours(start, end, frozenset(spec.get("domains", [])))


def _risk(value: Any, where: str) -> Risk:
    if value not in _RISK_BY_LABEL:
        raise PolicyConfigError(f"{where}: {value!r} is not one of green, yellow, red")
    return _RISK_BY_LABEL[value]
