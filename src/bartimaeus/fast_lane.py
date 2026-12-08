"""The fast lane: simple commands recognized by Home Assistant, without an LLM.

Home Assistant can recognize the most common sentences ("turn off the
kitchen light", "kitchen blind to 50%") in a few milliseconds. Only its
recognizer is used here (`conversation/agent/homeassistant/debug`), which
runs nothing: it says which intent it understood and on which entities.
From that a plan is built, which then follows the same road as the agent's
plans: validation, policy, confirmations, verified execution.

The lane is cautious on purpose. One doubt and the sentence goes to the agent:
- questions and sentences with negations, conditions or times (the
  language's `agent_words`: "not", "if", "in"...);
- intents other than on/off, brightness, position and temperature;
- sentences recognized only in part, or with parameters it cannot handle;
- sensitive devices (locks, alarms, valves, garages, gates, doors) or
  domains it does not know;
- a name that matches more than one device;
- entities Bartimaeus cannot see;
- a slow or unavailable recognizer.

Sentences without a room ("turn on the light") go to the agent for now:
Home Assistant resolves them with the room of the device that is
listening, which will come with the integration (Phase 2).

It is an API meant for debugging and it may change from one version to the
next: that is why any unexpected answer sends the sentence to the agent
instead of failing.
"""

from __future__ import annotations

import asyncio
import logging
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from bartimaeus.execution import is_delicate
from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.plan import Action, Plan, validate_plan

if TYPE_CHECKING:
    from bartimaeus.languages import Language

_LOGGER = logging.getLogger(__name__)

RECOGNIZE_COMMAND = "conversation/agent/homeassistant/debug"
SOURCE = "fast_lane"

# Intent -> domain -> service, as Home Assistant would run it.
_SERVICES: dict[str, dict[str, str]] = {
    "HassTurnOn": {
        "light": "turn_on",
        "switch": "turn_on",
        "fan": "turn_on",
        "media_player": "turn_on",
        "climate": "turn_on",
        "cover": "open_cover",
        "scene": "turn_on",
    },
    "HassTurnOff": {
        "light": "turn_off",
        "switch": "turn_off",
        "fan": "turn_off",
        "media_player": "turn_off",
        "climate": "turn_off",
        "cover": "close_cover",
    },
    "HassLightSet": {"light": "turn_on"},
    "HassSetPosition": {"cover": "set_cover_position"},
    "HassClimateSetTemperature": {"climate": "set_temperature"},
}

# Intent -> (slot with the value, service parameter).
_VALUES = {
    "HassLightSet": ("brightness", "brightness_pct"),
    "HassSetPosition": ("position", "position"),
    "HassClimateSetTemperature": ("temperature", "temperature"),
}

# Slots that only say what to act on.
_TARGET_SLOTS = frozenset({"name", "area", "floor", "domain", "device_class"})


class CommandSender(Protocol):
    async def command(self, command_type: str, **payload: Any) -> Any: ...


@dataclass(frozen=True)
class FastLaneResult:
    """What the fast lane decided for a sentence."""

    # The plan, or None if the sentence goes to the agent.
    plan: Plan | None
    # The intent Home Assistant recognized, if any.
    intent: str | None = None
    # Why the sentence goes to the agent (empty if there is a plan).
    reason: str = ""
    # How long the recognizer took.
    elapsed: float = 0.0


class FastLane:
    def __init__(
        self,
        client: CommandSender,
        language: Language,
        *,
        timeout: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._language = language
        self._timeout = timeout
        self._clock = clock

    async def propose(self, text: str, catalog: Catalog) -> FastLaneResult:
        """The plan for the sentence, if it is a simple command with no doubts."""
        if reason := agent_only(text, self._language):
            return FastLaneResult(None, reason=reason)
        started = self._clock()
        try:
            response = await asyncio.wait_for(
                self._client.command(
                    RECOGNIZE_COMMAND, sentences=[text], language=self._language.code
                ),
                self._timeout,
            )
            result = response["results"][0]
        except Exception as err:
            # It must never stop the sentence: at worst the agent answers.
            _LOGGER.warning("Home Assistant's recognizer is not available: %r", err)
            return FastLaneResult(
                None,
                reason=f"recognizer not available ({type(err).__name__})",
                elapsed=self._clock() - started,
            )
        elapsed = self._clock() - started
        try:
            plan, intent, reason = interpret(result, catalog)
        except Exception as err:
            _LOGGER.warning("Unexpected answer from the recognizer: %r", result, exc_info=True)
            return FastLaneResult(
                None, reason=f"unexpected answer ({type(err).__name__})", elapsed=elapsed
            )
        return FastLaneResult(plan, intent, reason, elapsed)


def agent_only(text: str, language: Language) -> str:
    """Why the sentence goes to the agent anyway; empty if the lane can try."""
    if "?" in text:
        return "it is a question"
    words = _words(text)
    if not words:
        return "empty sentence"
    if found := [w for w in words if w in language.agent_words]:
        return f"it contains “{found[0]}”"
    return ""


def interpret(
    result: Mapping[str, Any] | None, catalog: Catalog
) -> tuple[Plan | None, str | None, str]:
    """From the recognizer's result to the plan: (plan, intent, why not)."""
    if not result:
        return None, None, "Home Assistant did not recognize it"
    if result.get("source") != "builtin":
        # A custom sentence or an automation: it can do anything.
        return None, None, f"Home Assistant {result.get('source') or 'unknown'} sentence"
    intent = (result.get("intent") or {}).get("name")
    services = _SERVICES.get(intent or "")
    if services is None:
        return None, intent, f"intent {intent} not handled"
    if not result.get("match"):
        unmatched = result.get("unmatched_slots") or {}
        if unmatched:
            missing = ", ".join(f"{k}={v!r}" for k, v in unmatched.items())
            return None, intent, f"only partly recognized ({missing})"
        return None, intent, "nothing to act on (maybe the room is missing)"

    details: Mapping[str, Any] = result.get("details") or {}
    value_slot, parameter = _VALUES.get(intent or "", (None, None))
    if extra := sorted(set(details) - _TARGET_SLOTS - {value_slot}):
        return None, intent, f"parameters not handled: {', '.join(extra)}"
    data: dict[str, Any] = {}
    if value_slot is not None and parameter is not None:
        value = (details.get(value_slot) or {}).get("value")
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None, intent, f"value of {value_slot} is not a number: {value!r}"
        data[parameter] = int(value) if float(value).is_integer() else value

    targets: Mapping[str, Any] = result.get("targets") or {}
    if not targets:
        return None, intent, "no device matches"
    if any(not (t or {}).get("matched") for t in targets.values()):
        return None, intent, "not all targets matched"
    if "name" in details and len(targets) > 1:
        names = ", ".join(targets)
        return None, intent, f"the name matches more than one device ({names})"

    groups: dict[tuple[str, str], list[str]] = {}
    for entity_id in targets:
        entity = catalog.entities.get(entity_id)
        if entity is None:
            return None, intent, f"{entity_id} is not visible to Bartimaeus"
        if reason := _not_for_fast_lane(entity, services):
            return None, intent, reason
        key = (entity.domain, services[entity.domain])
        groups.setdefault(key, []).append(entity_id)

    plan = Plan(
        tuple(
            Action(domain, service, tuple(entity_ids), dict(data))
            for (domain, service), entity_ids in groups.items()
        ),
        source=SOURCE,
    )
    if problems := validate_plan(plan, catalog):
        return None, intent, "; ".join(problems)
    return plan, intent, ""


def _not_for_fast_lane(entity: Entity, services: Mapping[str, str]) -> str:
    if is_delicate(entity):
        return f"{entity.name} is a sensitive device"
    if entity.domain not in services:
        return f"domain {entity.domain} not handled by the fast lane"
    return ""


def _words(text: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    letters = "".join(c if c.isalnum() else " " for c in decomposed if not unicodedata.combining(c))
    return letters.split()
