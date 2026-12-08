"""Undo: put back what the last command changed.

The architecture planned a snapshot with `scene.create`, to be activated
again to undo. Here the snapshot is instead the state Bartimaeus already
knows, and "undo" becomes a plan like any other: it goes through the policy
and asks for confirmation. For three reasons:
- activating a scene would bypass the policy: if the last command locked
  the door, undoing it means unlocking it, a red action;
- the user hears what will be done ("I'll set the blind to 80%") and
  confirms it, as for any other plan;
- no temporary scenes in HA, which would show up in the catalog and, with
  the default settings, would even be exposed to Assist.

What the services can restore is restored: on or off and brightness, blind
positions, thermostat mode and temperature, locks, valves, volume. Light
colors and effects stay as they are. What cannot be put back (an alarm
that wants its code, a device Bartimaeus cannot see) is told to the user,
not silently ignored.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.plan import Action, Plan, validate_plan
from bartimaeus.simulation import OFF_STATES

_ON_OFF_DOMAINS = frozenset({"switch", "fan", "input_boolean", "humidifier", "media_player"})

# Attributes that "undo" cannot restore: if they changed, the user is told.
_NOT_RESTORED = {
    "light": (
        "hs_color",
        "rgb_color",
        "rgbw_color",
        "rgbww_color",
        "xy_color",
        "color_temp_kelvin",
        "effect",
    ),
    "fan": ("percentage", "preset_mode", "oscillating", "direction"),
    "climate": (
        "target_temp_low",
        "target_temp_high",
        "target_humidity",
        "preset_mode",
        "fan_mode",
        "swing_mode",
    ),
    "humidifier": ("humidity", "mode"),
    "cover": ("current_tilt_position",),
    "media_player": ("source", "sound_mode", "is_volume_muted", "media_content_id"),
}


@dataclass(frozen=True)
class Snapshot:
    """The state of the entities a plan touches, before running it."""

    entities: Mapping[str, Entity]
    # Entities commanded (for example by a scene) that Bartimaeus cannot see.
    unseen: tuple[str, ...] = ()

    def restricted_to(self, other: Snapshot) -> Snapshot:
        """Only the entities also in `other` (e.g. those really commanded)."""
        return Snapshot(
            {e: v for e, v in self.entities.items() if e in other.entities},
            tuple(u for u in self.unseen if u in other.unseen),
        )


@dataclass(frozen=True)
class Restore:
    """The plan that puts things back, and what cannot be put back."""

    plan: Plan | None
    lost: tuple[str, ...] = ()


def take_snapshot(plan: Plan, catalog: Catalog) -> Snapshot:
    """Snapshot of the plan's entities; for a scene, of the devices it controls."""
    entities: dict[str, Entity] = {}
    unseen: list[str] = []
    for entity_id in plan.entity_ids:
        entity = catalog.entities.get(entity_id)
        if entity is None:
            continue
        if entity.domain != "scene":
            entities.setdefault(entity_id, entity)
            continue
        members = entity.attributes.get("entity_id")
        if not isinstance(members, list):
            unseen.append(entity.name)
            continue
        for member_id in members:
            member = catalog.entities.get(member_id)
            if member is None:
                unseen.append(str(member_id))
            else:
                entities.setdefault(member_id, member)
    return Snapshot(entities, tuple(dict.fromkeys(unseen)))


def restore_plan(snapshot: Snapshot, catalog: Catalog) -> Restore:
    """The actions that bring the entities back to the snapshot's state.

    Only for the entities that changed. Every action is validated like those
    the agent proposes; invalid ones end up among what cannot be put back.
    """
    lost: list[str] = list(snapshot.unseen)
    todo: list[tuple[Entity, list[tuple[str, dict]]]] = []
    for entity_id, before in snapshot.entities.items():
        now = catalog.entities.get(entity_id)
        if now is None:
            lost.append(before.name)
            continue
        steps = _restore(before, now, catalog)
        if steps is None or _unrestorable_change(before, now):
            # What can be restored is restored, but the user is told it is not everything.
            lost.append(now.name)
        if steps:
            todo.append((now, steps))

    # In rounds: first every entity's first step, then the second... So an
    # entity's steps keep their order, and equal steps are grouped together.
    valid: list[Action] = []
    dropped: set[str] = set()
    for index in range(max((len(steps) for _, steps in todo), default=0)):
        groups: dict[tuple[str, str, tuple[tuple[str, Any], ...]], list[Entity]] = {}
        for entity, steps in todo:
            if index < len(steps) and entity.entity_id not in dropped:
                service, data = steps[index]
                key = (entity.domain, service, tuple(sorted(data.items())))
                groups.setdefault(key, []).append(entity)
        for (domain, service, data), entities in groups.items():
            ids = tuple(e.entity_id for e in entities)
            action = Action(domain, service, ids, dict(data))
            if validate_plan(Plan((action,)), catalog):
                lost += [e.name for e in entities]
                dropped.update(ids)
            else:
                valid.append(action)
    plan = Plan(tuple(valid), source="undo") if valid else None
    return Restore(plan, tuple(dict.fromkeys(lost)))


def _unrestorable_change(before: Entity, now: Entity) -> bool:
    """True if something changed that the restore steps do not touch."""
    if before.state in OFF_STATES or now.state in OFF_STATES:
        return False  # when off, only the state counts
    if now.domain == "media_player" and before.state != now.state:
        return True  # from "playing" to "paused": playback is not resumed
    attributes = _NOT_RESTORED.get(now.domain, ())
    return any(before.attributes.get(a) != now.attributes.get(a) for a in attributes)


def _restore(before: Entity, now: Entity, catalog: Catalog) -> list[tuple[str, dict]] | None:
    """Services and parameters to go back to `before`; [] if none needed, None if impossible."""
    if before.state == now.state and before.attributes == now.attributes:
        return []
    if before.state in ("unavailable", "unknown"):
        return None
    steps = _steps(before, now)
    if steps is None:
        return None
    services = catalog.services.get(now.domain, {})
    for service, _ in steps:
        offered = services.get(service)
        if offered is None or not offered.applies_to(now):
            return None
    return steps


def _steps(before: Entity, now: Entity) -> list[tuple[str, dict]] | None:
    b, n = before.attributes, now.attributes
    match now.domain:
        case "light":
            if before.state == "off":
                return [] if now.state == "off" else [("turn_off", {})]
            data = {}
            # Compared in percent, as it is set: 180 becomes 71%, that is 181.
            if _number(b.get("brightness")):
                percent = max(1, round(b["brightness"] * 100 / 255))
                now_percent = (
                    round(n["brightness"] * 100 / 255) if _number(n.get("brightness")) else None
                )
                if percent != now_percent:
                    data["brightness_pct"] = percent
            return [("turn_on", data)] if now.state == "off" or data else []
        case domain if domain in _ON_OFF_DOMAINS:
            was_off, is_off = before.state in OFF_STATES, now.state in OFF_STATES
            steps: list[tuple[str, dict]] = []
            if was_off != is_off:
                steps.append(("turn_off" if was_off else "turn_on", {}))
            volume = b.get("volume_level")
            if (
                domain == "media_player"
                and not was_off
                and _number(volume)
                and volume != n.get("volume_level")
            ):
                steps.append(("volume_set", {"volume_level": volume}))
            return steps
        case "cover":
            position = b.get("current_position")
            if _number(position) and before.state in ("open", "closed"):
                if position == n.get("current_position") and now.state == before.state:
                    return []
                return [("set_cover_position", {"position": position})]
            if before.state in ("open", "closed"):
                if now.state == before.state:
                    return []
                return [("open_cover" if before.state == "open" else "close_cover", {})]
            return None
        case "climate":
            temperature = b.get("temperature")
            new_temperature = _number(temperature) and temperature != n.get("temperature")
            new_mode = before.state != now.state
            modes = b.get("hvac_modes")
            if new_mode and (not isinstance(modes, list) or before.state not in modes):
                return None
            if new_temperature and new_mode:
                # A single command: a thermostat that is off might refuse the temperature.
                return [
                    ("set_temperature", {"temperature": temperature, "hvac_mode": before.state})
                ]
            if new_temperature:
                return [("set_temperature", {"temperature": temperature})]
            return [("set_hvac_mode", {"hvac_mode": before.state})] if new_mode else []
        case "lock":
            if now.state == before.state:
                return []
            services = {"locked": "lock", "unlocked": "unlock"}
            return [(services[before.state], {})] if before.state in services else None
        case "valve":
            if now.state == before.state:
                return []
            services = {"open": "open_valve", "closed": "close_valve"}
            return [(services[before.state], {})] if before.state in services else None
        case "script" | "automation" | "button":
            return None  # what they did cannot be undone
        case _:
            # Alarms (they want a code) and everything else: if the state
            # changed, I cannot put it back.
            return [] if now.state == before.state else None


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
