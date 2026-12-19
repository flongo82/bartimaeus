"""The plan: the list of Home Assistant actions that Bartimaeus proposes.

A plan comes from the agent or from the fast lane, and it is never run as
it is: first it is validated against the catalog, then the policy judges
it. The sentence that describes it to the user is also built here, from
the validated plan and not from the LLM's text: what the user confirms is
exactly what will run.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from bartimaeus.ha.catalog import Catalog, Entity, Service
from bartimaeus.languages.base import upper_first

if TYPE_CHECKING:
    from bartimaeus.languages import Language


@dataclass(frozen=True)
class Action:
    domain: str
    service: str
    entity_ids: tuple[str, ...]
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Plan:
    actions: tuple[Action, ...]
    # What whoever proposed the plan had to guess.
    assumptions: tuple[str, ...] = ()
    # Who proposed it: "agent", "fast_lane" or "undo".
    source: str = "agent"
    # Words of the request the agent read as words of the house's names:
    # (heard, meant). Checked before the house memory learns them.
    heard_as: tuple[tuple[str, str], ...] = ()

    @property
    def entity_ids(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for action in self.actions:
            seen.update(dict.fromkeys(action.entity_ids))
        return tuple(seen)


class PlanError(ValueError):
    """The plan is not in the expected format."""


def plan_from_tool_input(data: Mapping[str, Any], *, source: str = "agent") -> Plan:
    """Build a plan from the arguments of the `propose_plan` tool."""
    try:
        actions = tuple(
            Action(
                domain=str(item["domain"]),
                service=str(item["service"]),
                entity_ids=tuple(dict.fromkeys(str(e) for e in item["entity_ids"])),
                data={str(p["name"]): p["value"] for p in item.get("parameters") or []},
            )
            for item in data["actions"]
        )
        assumptions = tuple(str(a) for a in data.get("assumptions") or [] if str(a).strip())
        heard_as = tuple(
            (str(item["heard"]), str(item["meant"])) for item in data.get("heard_as") or []
        )
    except (KeyError, TypeError) as err:
        raise PlanError(f"malformed plan: {err!r}") from err
    return Plan(actions, assumptions, source, heard_as)


def validate_plan(plan: Plan, catalog: Catalog) -> list[str]:
    """Problems of the plan against the catalog; an empty list if it is valid."""
    if not plan.actions:
        return ["the plan has no actions"]
    problems: list[str] = []
    for action in plan.actions:
        problems += _validate_action(action, catalog)
    return problems


def _validate_action(action: Action, catalog: Catalog) -> list[str]:
    label = f"{action.domain}.{action.service}"
    service = catalog.services.get(action.domain, {}).get(action.service)
    if service is None:
        return [f"the service {label} does not exist"]
    if not action.entity_ids:
        return [f"{label}: no entity given"]

    problems: list[str] = []
    entities: list[Entity] = []
    for entity_id in action.entity_ids:
        entity = catalog.entities.get(entity_id)
        if entity is None:
            problems.append(f"{label}: the entity {entity_id} does not exist or is not visible")
        elif not service.applies_to(entity):
            problems.append(f"{label}: the entity {entity_id} does not support this action")
        else:
            entities.append(entity)
    return problems + _validate_data(label, service, action.data, entities)


def _validate_data(
    label: str, service: Service, data: Mapping[str, Any], entities: Sequence[Entity]
) -> list[str]:
    fields = {f.name: f for f in service.fields}
    problems = [
        f"{label}: the parameter {name!r} does not exist" for name in data if name not in fields
    ]
    problems += [
        f"{label}: the required parameter {f.name!r} is missing"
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
            return [f"{label}: {name!r} must be a number"]
        spec = selector["number"] or {}
        low, high = spec.get("min"), spec.get("max")
        if (low is not None and value < low) or (high is not None and value > high):
            return [f"{label}: {name!r}={value} is outside the range {low}–{high}"]
    elif "boolean" in selector:
        if not isinstance(value, bool):
            return [f"{label}: {name!r} must be true or false"]
    elif "state" in selector:
        # E.g. hvac_mode: the value must be one of those the entity offers.
        attribute = (selector["state"] or {}).get("attribute")
        for entity in entities:
            allowed = entity.attributes.get(attribute) if attribute else None
            if isinstance(allowed, list) and value not in allowed:
                return [f"{label}: {name!r}={value!r} is not in {allowed} for {entity.entity_id}"]
    return []


def describe_plan(plan: Plan, catalog: Catalog, language: Language, *, done: bool = False) -> str:
    """The sentence that describes the plan, e.g. 'I'll close Kitchen blind and Bedroom blind'.

    With `done=True` the same sentence in the past: 'I closed ...'.
    """
    parts = []
    for action in plan.actions:
        names = [
            catalog.entities[e].name if e in catalog.entities else e for e in action.entity_ids
        ]
        parts.append(
            language.describe_action(action.domain, action.service, names, action.data, done=done)
        )
    return upper_first("; ".join(parts))
