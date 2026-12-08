"""The expected effects of actions: how an entity's state changes after a service.

They are needed in two places:
- with the sample house (chat and evals), where no action reaches Home
  Assistant but after a "yes" the state changes as it really would: so the
  agent sees the shutter it just closed as closed and does not close it again;
- with Home Assistant, to check that the action took effect.

The simulation covers the common services (those in `PREDICTABLE`); for the
others the state stays as it is. Scenes change nothing: the snapshot does
not say which states they set.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bartimaeus.ha.catalog import Entity
from bartimaeus.plan import Action

# Service -> new state, when that is all it takes.
_NEW_STATE = {
    "turn_off": "off",
    "open_cover": "open",
    "close_cover": "closed",
    "lock": "locked",
    "unlock": "unlocked",
    "open": "open",
    "open_valve": "open",
    "close_valve": "closed",
    "alarm_arm_home": "armed_home",
    "alarm_arm_away": "armed_away",
    "alarm_arm_night": "armed_night",
    "alarm_disarm": "disarmed",
}

# Services whose effect `simulate` can predict.
PREDICTABLE = frozenset(
    {
        "turn_on",
        "toggle",
        "set_cover_position",
        "set_temperature",
        "set_hvac_mode",
        "volume_set",
        *_NEW_STATE,
    }
)

# States in which a device counts as off.
OFF_STATES = frozenset({"off", "standby"})


def simulate(entity: Entity, action: Action) -> dict[str, Any]:
    """The entity's state and attributes after the action, in HA's state format."""
    state = entity.state
    attributes = dict(entity.attributes)
    data: Mapping[str, Any] = action.data
    service = action.service

    if entity.domain == "scene":
        pass
    elif service == "turn_on":
        state = _on_state(entity)
        if isinstance(data.get("brightness_pct"), int | float):
            attributes["brightness"] = round(data["brightness_pct"] * 255 / 100)
    elif service == "toggle":
        state, attributes = _toggled(entity, attributes)
    elif service in _NEW_STATE:
        state = _NEW_STATE[service]
        if entity.domain == "cover" and "current_position" in attributes:
            attributes["current_position"] = 100 if state == "open" else 0
    elif service == "set_cover_position" and isinstance(data.get("position"), int | float):
        attributes["current_position"] = data["position"]
        state = "closed" if data["position"] == 0 else "open"
    elif service == "set_temperature":
        if "temperature" in data:
            attributes["temperature"] = data["temperature"]
        state = str(data.get("hvac_mode", state))
    elif service == "set_hvac_mode" and "hvac_mode" in data:
        state = str(data["hvac_mode"])
    elif service == "volume_set" and "volume_level" in data:
        attributes["volume_level"] = data["volume_level"]
    return {"state": state, "attributes": attributes}


def _toggled(entity: Entity, attributes: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if entity.domain == "cover":
        # Like HA: an open (or opening) cover closes.
        state = "closed" if entity.state in ("open", "opening") else "open"
        if "current_position" in attributes:
            attributes["current_position"] = 100 if state == "open" else 0
        return state, attributes
    if entity.state in OFF_STATES:
        return _on_state(entity), attributes
    return "off", attributes


def _on_state(entity: Entity) -> str:
    if entity.domain != "climate":
        return "on"
    # A thermostat turned on goes back to the first mode other than "off".
    modes = entity.attributes.get("hvac_modes")
    if isinstance(modes, list):
        return next((str(m) for m in modes if m != "off"), entity.state)
    return entity.state
