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

Only what the command changed is put back. A command that set the
thermostat's temperature undoes the temperature, not the mode someone else
chose later. And if someone else changed the very thing Bartimaeus
commanded, after it, that is their decision: the device is left as it is,
and the user is told why.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.plan import Action, Plan, validate_plan
from bartimaeus.simulation import OFF_STATES

_ON_OFF_DOMAINS = frozenset({"switch", "fan", "input_boolean", "humidifier", "media_player"})

# What a command can change on an entity. "other" is everything the restore
# steps do not model (colors, effects...): with it, the whole entity counts.
_ATTRIBUTE_OF = {
    "brightness": "brightness",
    "position": "current_position",
    "temperature": "temperature",
    "volume": "volume_level",
}
_ALL = frozenset({"state", *_ATTRIBUTE_OF, "other"})
# Differences within these are noise (rounding), not someone else's decision.
_TOLERANCE = {"brightness": 3, "position": 2, "temperature": 0.5, "volume": 0.02}
_BRIGHTNESS_PARAMETERS = frozenset(
    {"brightness", "brightness_pct", "brightness_step", "brightness_step_pct", "transition"}
)
# States in which the final value is not known yet.
_MOVING = frozenset({"opening", "closing", "locking", "unlocking", "arming", "pending"})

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
    # What the plan commanded on each entity (see `_ALL`); missing means everything.
    commanded: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # The state seen right after running (see `observed`): what changes after
    # it was done by someone else.
    after: Mapping[str, Entity] = field(default_factory=dict)

    def restricted_to(self, other: Snapshot) -> Snapshot:
        """Only the entities also in `other` (e.g. those really commanded), with
        what `other` commanded on them."""
        return Snapshot(
            {e: v for e, v in self.entities.items() if e in other.entities},
            tuple(u for u in self.unseen if u in other.unseen),
            {e: c for e, c in other.commanded.items() if e in self.entities},
            {e: v for e, v in self.after.items() if e in other.entities},
        )

    def observed(self, catalog: Catalog) -> Snapshot:
        """The snapshot with the state seen now, right after running the plan."""
        after = {e: catalog.entities[e] for e in self.entities if e in catalog.entities}
        return replace(self, after=after)


@dataclass(frozen=True)
class Restore:
    """The plan that puts things back, and what cannot be put back."""

    plan: Plan | None
    lost: tuple[str, ...] = ()
    # Entities someone else changed after the command, in what it had changed:
    # left as they are.
    changed_since: tuple[str, ...] = ()


def take_snapshot(plan: Plan, catalog: Catalog) -> Snapshot:
    """Snapshot of the plan's entities; for a scene, of the devices it controls."""
    entities: dict[str, Entity] = {}
    unseen: list[str] = []
    commanded: dict[str, set[str]] = {}
    for action in plan.actions:
        for entity_id in action.entity_ids:
            entity = catalog.entities.get(entity_id)
            if entity is None:
                continue
            if entity.domain != "scene":
                entities.setdefault(entity_id, entity)
                commanded.setdefault(entity_id, set()).update(_commanded(action))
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
                    # A scene sets everything it stores.
                    entities.setdefault(member_id, member)
                    commanded.setdefault(member_id, set()).update(_ALL)
    return Snapshot(
        entities,
        tuple(dict.fromkeys(unseen)),
        {e: frozenset(c) for e, c in commanded.items()},
    )


def _commanded(action: Action) -> frozenset[str]:
    """What an action changes on its entities; when in doubt, everything."""
    service, data = action.service, set(action.data)
    match action.domain:
        case "light":
            # Off and on again, a light also changes brightness.
            extra = {"other"} if data - _BRIGHTNESS_PARAMETERS else set()
            return frozenset({"state", "brightness", *extra})
        case "cover":
            return _ALL if "tilt" in service else frozenset({"state", "position"})
        case "climate":
            if service == "set_temperature" and data <= {"temperature", "hvac_mode"}:
                return frozenset({"temperature"} | ({"state"} if "hvac_mode" in data else set()))
            if service in ("set_hvac_mode", "turn_on", "turn_off"):
                return frozenset({"state"})
        case "media_player" if service == "volume_set":
            return frozenset({"volume"})
        case "lock" | "valve":
            return frozenset({"state"})
    if (
        action.domain in _ON_OFF_DOMAINS
        and service in ("turn_on", "turn_off", "toggle")
        and not data
    ):
        return frozenset({"state"})
    return _ALL


def restore_plan(snapshot: Snapshot, catalog: Catalog) -> Restore:
    """The actions that bring the entities back to the snapshot's state.

    Only for the entities that changed. Every action is validated like those
    the agent proposes; invalid ones end up among what cannot be put back.
    """
    lost: list[str] = list(snapshot.unseen)
    changed_since: list[str] = []
    todo: list[tuple[Entity, list[tuple[str, dict]]]] = []
    for entity_id, before in snapshot.entities.items():
        now = catalog.entities.get(entity_id)
        if now is None:
            lost.append(before.name)
            continue
        commanded = snapshot.commanded.get(entity_id, _ALL)
        # What the command did not touch stays as it is now.
        before = _target(before, now, commanded)
        steps = _restore(before, now, catalog)
        if steps == [] and not _unrestorable_change(before, now):
            continue  # already as before, whoever put it back
        after = snapshot.after.get(entity_id)
        if after is not None and _changed(after, now, commanded):
            changed_since.append(now.name)
            continue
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
    return Restore(plan, tuple(dict.fromkeys(lost)), tuple(changed_since))


def _aspect(entity: Entity, aspect: str) -> Any:
    if aspect == "state":
        return entity.state
    return entity.attributes.get(_ATTRIBUTE_OF[aspect])


def _changed(after: Entity, now: Entity, commanded: Iterable[str]) -> bool:
    """True if something the command changed is different from right after it."""
    if after.state in _MOVING:
        return False  # still on its way: its final value is not known
    for aspect in commanded:
        if aspect == "other":
            continue
        old, new = _aspect(after, aspect), _aspect(now, aspect)
        if _number(old) and _number(new):
            if abs(old - new) > _TOLERANCE[aspect]:
                return True
        elif old != new:
            return True
    return False


def _target(before: Entity, now: Entity, commanded: frozenset[str]) -> Entity:
    """The state to go back to: `before` in what was commanded, `now` in the rest."""
    if "other" in commanded:
        return before
    attributes = dict(now.attributes)
    for aspect, attribute in _ATTRIBUTE_OF.items():
        if aspect not in commanded:
            continue
        if attribute in before.attributes:
            attributes[attribute] = before.attributes[attribute]
        else:
            attributes.pop(attribute, None)
    state = before.state if "state" in commanded else now.state
    return replace(now, state=state, attributes=attributes)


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
