"""Running plans and checking their effect.

Three executors with the same interface:
- `DryRunExecutor` runs nothing (chat connected to HA in dry-run mode);
- `SimulatedExecutor` applies the expected effects to the catalog (sample house);
- `HAExecutor` really calls the Home Assistant services and checks that the
  entities' state changes.

Rules of `HAExecutor`:
- actions go out in order, and each one is checked before the next goes
  out: the next may depend on it ("turn on the kitchen light and turn off
  the ceiling light" must not leave the room dark). At the first error, or
  the first device that does not react, it stops, and the report says what
  was done and what was not: never run part of a plan silently. If HA does
  not answer, the command may have arrived anyway: then the answer is "I
  don't know", not "I couldn't";
- what HA answered and what was observed are kept apart. A device that was
  already as requested shows nothing, whatever HA answers: it is "already",
  not "done". A service whose effect the state cannot show is "unverified":
  the user hears that the command went out, not that it worked. So is any
  command to a device whose state Home Assistant only assumes (a blind on
  radio remote control): its state is the last command, not the device, so
  it is never "already" and never "done";
- the check uses no fixed waits. It follows the state the catalog receives
  from HA's events and ends as soon as every entity has reacted, or when
  time is up. A blind that is "closing" counts as a reaction: a voice
  assistant does not wait for the seconds of its travel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.ha.client import HACommandError
from bartimaeus.plan import Action, Plan
from bartimaeus.simulation import OFF_STATES, PREDICTABLE, simulate

if TYPE_CHECKING:
    from bartimaeus.languages import Language


class Status(StrEnum):
    """Outcome of an action on an entity."""

    DONE = "done"
    MOVING = "moving"  # it reacted and is moving (e.g. a blind closing)
    ALREADY = "already"  # it was already as requested: nothing to observe
    UNVERIFIED = "unverified"  # it ran, but the state cannot say whether it worked
    NO_RESPONSE = "no_response"
    FAILED = "failed"  # HA refused the command
    UNCERTAIN = "uncertain"  # HA did not answer the command: it may have run it
    SKIPPED = "skipped"  # an earlier action failed
    DRY_RUN = "dry_run"


# The entity is as requested, or at least the command went out without errors.
WORKED = frozenset({Status.DONE, Status.MOVING, Status.ALREADY, Status.UNVERIFIED, Status.DRY_RUN})
# Seen doing what it had to (or a dry run, where there is nothing to see).
VERIFIED = WORKED - {Status.UNVERIFIED}
# Changed by the command.
CHANGED = frozenset({Status.DONE, Status.MOVING, Status.DRY_RUN})
# Statuses that mean the plan did not go through as a whole.
PROBLEMS = frozenset({Status.FAILED, Status.UNCERTAIN, Status.NO_RESPONSE, Status.SKIPPED})

# When an entity is in several actions, the status that counts is the worst
# one; "done" beats "already", since one of the actions did change it.
_SEVERITY = (
    Status.FAILED,
    Status.UNCERTAIN,
    Status.NO_RESPONSE,
    Status.SKIPPED,
    Status.UNVERIFIED,
    Status.MOVING,
    Status.DONE,
    Status.ALREADY,
    Status.DRY_RUN,
)


@dataclass(frozen=True)
class EntityResult:
    entity_id: str
    name: str
    status: Status
    before: str | None = None
    after: str | None = None
    # Locks, doors, gates...: if they are still moving, the user is told.
    delicate: bool = False


@dataclass(frozen=True)
class StepResult:
    """The outcome of one action of the plan, entity by entity."""

    action: Action
    statuses: Mapping[str, Status]
    # Home Assistant's message, if it refused the action.
    error: str | None = None


@dataclass(frozen=True)
class ExecutionReport:
    # One result per entity: the worst status among the actions that touch it.
    results: tuple[EntityResult, ...]
    dry_run: bool
    # Home Assistant's message for the action that failed.
    error: str | None = None
    # How many of the plan's actions went out to HA; None if all of them.
    sent: int | None = None
    # One result per action, in order (only from `HAExecutor`).
    steps: tuple[StepResult, ...] = ()

    @property
    def ok(self) -> bool:
        """True if every entity was seen doing what it had to."""
        return all(r.status in VERIFIED for r in self.results)

    @property
    def worked(self) -> bool:
        """True if at least one entity did what it had to."""
        return any(r.status in WORKED for r in self.results)

    @property
    def partial(self) -> bool:
        """True if something worked and something did not."""
        return self.worked and any(r.status in PROBLEMS for r in self.results)

    def names(self, statuses: Iterable[Status]) -> list[str]:
        wanted = set(statuses)
        return [r.name for r in self.results if r.status in wanted]

    def problems(self, language: Language) -> list[str]:
        """What went wrong, to tell the user; an empty list if everything went well."""
        problems = []
        if failed := self.names([Status.FAILED]):
            problems.append(language.failed(failed))
        if uncertain := self.names([Status.UNCERTAIN]):
            problems.append(language.uncertain(uncertain))
        if silent := self.names([Status.NO_RESPONSE]):
            problems.append(language.no_response(silent))
        if skipped := self.names([Status.SKIPPED]):
            problems.append(language.skipped(skipped))
        return problems

    def notes(self, language: Language) -> list[str]:
        """Warnings even when everything went well: a door that is still moving."""
        moving = [r.name for r in self.results if r.status is Status.MOVING and r.delicate]
        return [language.still_moving(moving)] if moving else []


class Executor(Protocol):
    dry_run: bool

    async def execute(self, plan: Plan) -> ExecutionReport: ...


@dataclass
class DryRunExecutor:
    """Runs nothing: records the plans that would have run."""

    catalog: Callable[[], Catalog] | None = None
    dry_run: bool = True
    executed: list[Plan] = field(default_factory=list)

    async def execute(self, plan: Plan) -> ExecutionReport:
        self.executed.append(plan)
        entities = self.catalog().entities if self.catalog else {}
        results = []
        for entity_id in plan.entity_ids:
            entity = entities.get(entity_id)
            state = entity.state if entity else None
            name = entity.name if entity else entity_id
            results.append(EntityResult(entity_id, name, Status.DRY_RUN, state, state))
        return ExecutionReport(tuple(results), dry_run=True)


@dataclass
class SimulatedExecutor:
    """Executor of the sample house: updates the catalog instead of calling HA."""

    catalog: Callable[[], Catalog]
    dry_run: bool = True
    executed: list[Plan] = field(default_factory=list)

    async def execute(self, plan: Plan) -> ExecutionReport:
        catalog = self.catalog()
        before = {e: catalog.entities[e].state for e in plan.entity_ids if e in catalog.entities}
        for action in plan.actions:
            for entity_id in action.entity_ids:
                entity = catalog.entities.get(entity_id)
                if entity is not None:
                    catalog.update_state(entity_id, simulate(entity, action))
        self.executed.append(plan)
        results = tuple(
            EntityResult(
                entity_id,
                catalog.entities[entity_id].name,
                Status.DONE,
                before[entity_id],
                catalog.entities[entity_id].state,
            )
            for entity_id in plan.entity_ids
            if entity_id in catalog.entities
        )
        return ExecutionReport(results, dry_run=True)


class ServiceCaller(Protocol):
    async def command(self, command_type: str, **payload: Any) -> Any: ...


@dataclass
class HAExecutor:
    """Really runs the plan on Home Assistant and checks that the entities react.

    `catalog` must be kept up to date by HA's events (`CatalogManager`): the
    check reads the entities' state from there.
    """

    client: ServiceCaller
    catalog: Callable[[], Catalog]
    verify_timeout: float = 3.0
    call_timeout: float = 10.0
    poll_interval: float = 0.05
    dry_run: bool = field(default=False, init=False)

    async def execute(self, plan: Plan) -> ExecutionReport:
        before = {e: self.catalog().entities.get(e) for e in plan.entity_ids}
        steps: list[StepResult] = []
        error = None
        sent = 0
        for action in plan.actions:
            if error is not None or (steps and _stopped(steps[-1])):
                steps.append(StepResult(action, dict.fromkeys(action.entity_ids, Status.SKIPPED)))
                continue
            step = await self._run(action)
            sent += 1
            error = step.error if step.error is not None else error
            steps.append(step)

        now = self.catalog().entities
        results = []
        for entity_id, entity in before.items():
            current = now.get(entity_id)
            known = current or entity
            # Skipped only if none of its actions went out: "I didn't touch it" must be true.
            ran = [
                s.statuses[entity_id]
                for s in steps
                if s.statuses.get(entity_id, Status.SKIPPED) is not Status.SKIPPED
            ]
            status = _worst(ran) if ran else Status.SKIPPED
            results.append(
                EntityResult(
                    entity_id,
                    known.name if known else entity_id,
                    status,
                    entity.state if entity else None,
                    current.state if current else None,
                    delicate=known is not None and is_delicate(known),
                )
            )
        return ExecutionReport(
            tuple(results), dry_run=False, error=error, sent=sent, steps=tuple(steps)
        )

    async def _run(self, action: Action) -> StepResult:
        """Send one action and wait for its entities to react."""
        catalog = self.catalog()
        entities = catalog.entities
        expected: dict[str, Expectation | None] = {}
        already: set[str] = set()
        for entity_id in action.entity_ids:
            entity = entities.get(entity_id)
            if entity is not None and catalog.assumed(entity):
                # Nothing to observe: what the state shows is only the command.
                expected[entity_id] = None
                continue
            exp = expectation(entity, [action]) if entity is not None else None
            if exp is not None and exp.changed_from is None and check(entity, exp) is Status.DONE:
                # Already as requested: nothing will show, whatever HA answers.
                already.add(entity_id)
            else:
                expected[entity_id] = exp
        failure: Status | None = None
        error = None
        try:
            async with asyncio.timeout(self.call_timeout):
                await self.client.command(
                    "call_service",
                    domain=action.domain,
                    service=action.service,
                    service_data=dict(action.data),
                    target={"entity_id": list(action.entity_ids)},
                )
        except HACommandError as err:
            failure, error = Status.FAILED, str(err)
        except Exception as err:
            # Timeout or dropped connection: the command may have arrived.
            failure = Status.UNCERTAIN
            error = str(err) or "no answer from Home Assistant"
        # After an error the entities are checked too: HA may have commanded
        # some of them before the error, or commanded them without answering.
        fallback = dict.fromkeys(expected, failure) if failure is not None else {}
        statuses = await self._verify(expected, fallback)
        statuses.update(dict.fromkeys(already, Status.ALREADY))
        ordered = {e: statuses[e] for e in action.entity_ids}
        return StepResult(action, ordered, error)

    async def _verify(
        self, expected: Mapping[str, Expectation | None], fallback: Mapping[str, Status]
    ) -> dict[str, Status]:
        """Wait for the entities to react; those that don't get their `fallback` status
        (failed or uncertain, for the action that failed) or NO_RESPONSE."""
        result = {
            e: fallback.get(e, Status.UNVERIFIED) for e, exp in expected.items() if exp is None
        }
        waiting = {e: exp for e, exp in expected.items() if exp is not None}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.verify_timeout
        while True:
            entities = self.catalog().entities
            for entity_id, exp in list(waiting.items()):
                status = check(entities.get(entity_id), exp)
                if status is not None:
                    result[entity_id] = status
                    del waiting[entity_id]
            if not waiting or loop.time() >= deadline:
                break
            await asyncio.sleep(self.poll_interval)
        result.update({e: fallback.get(e, Status.NO_RESPONSE) for e in waiting})
        return result


def _stopped(step: StepResult) -> bool:
    """True if the plan must stop after this step: an entity did not react."""
    return any(status is Status.NO_RESPONSE for status in step.statuses.values())


def _worst(statuses: Iterable[Status]) -> Status:
    return min(statuses, key=_SEVERITY.index)


def is_delicate(entity: Entity) -> bool:
    """Entities whose unfinished movement must be reported: locks, doors, gates."""
    if entity.domain in ("lock", "alarm_control_panel", "valve"):
        return True
    return entity.domain == "cover" and entity.device_class in ("garage", "gate", "door")


# --- Checking the effect -------------------------------------------------------

# Attributes checked when the action changes them, with the allowed tolerance.
_TOLERANCE = {"brightness": 3, "current_position": 2, "temperature": 0.5, "volume_level": 0.02}

# Parameters whose effect `simulate` knows; with others the outcome cannot be predicted.
_MODELED = {
    "turn_on": {"brightness_pct"},
    "set_cover_position": {"position"},
    "set_temperature": {"temperature", "hvac_mode"},
    "set_hvac_mode": {"hvac_mode"},
    "volume_set": {"volume_level"},
}
# Parameters that do not change the final state.
_HARMLESS = {"transition", "code"}
# Services that set a precise state (after a turn_on, this is what counts).
_STATE_SETTERS = frozenset({"set_cover_position", "set_hvac_mode"}) | (
    PREDICTABLE - {"turn_on", "toggle", "set_temperature", "volume_set"}
)

_MOVING = {"closed": "closing", "open": "opening", "locked": "locking", "unlocked": "unlocking"}

_NOT_ON = OFF_STATES | {"unavailable", "unknown"}

# A stop takes a device out of these states: in none of them, it is already still.
_STOPS: Mapping[tuple[str, str], frozenset[str]] = {
    ("cover", "stop_cover"): frozenset({"opening", "closing"}),
    ("vacuum", "stop"): frozenset({"cleaning", "returning"}),
    ("vacuum", "pause"): frozenset({"cleaning", "returning"}),
    ("media_player", "media_stop"): frozenset({"playing", "paused", "buffering"}),
    ("media_player", "media_pause"): frozenset({"playing", "buffering"}),
}


@dataclass(frozen=True)
class Expectation:
    """What an entity must show after the actions."""

    state: str
    attributes: Mapping[str, float] = field(default_factory=dict)
    # It is enough that it is on, in any way (a player "playing", a thermostat "heat").
    any_on: bool = False
    # Moving states that count as a reaction.
    moving: frozenset[str] = frozenset()
    # For scenes: it is enough that the state (the time of the last activation) changes.
    changed_from: str | None = None
    # Other states that count as success (e.g. "unlocked" after opening a lock).
    accepted: frozenset[str] = frozenset()
    # For stops: it is enough that the state is none of these ("opening", "closing").
    leaves: frozenset[str] = frozenset()


def expectation(entity: Entity, actions: Sequence[Action]) -> Expectation | None:
    """What must show after the actions; None if the state cannot say."""
    if not actions:
        return None
    if entity.domain == "scene":
        return Expectation(entity.state, changed_from=entity.state)
    if entity.domain in ("script", "automation"):
        return None  # a quick script's state is back to "off" before anyone looks
    if len(actions) == 1 and (stops := _STOPS.get((entity.domain, actions[0].service))):
        return Expectation(entity.state, leaves=stops)
    for action in actions:
        if action.service not in PREDICTABLE:
            return None
        if set(action.data) - _MODELED.get(action.service, set()) - _HARMLESS:
            return None
    moving_cover = entity.domain == "cover" and entity.state in ("opening", "closing")
    if moving_cover and any(a.service == "toggle" for a in actions):
        return None  # on a moving blind HA stops it, it does not reverse it
    current = entity
    any_on = False
    for action in actions:
        predicted = simulate(current, action)
        current = replace(current, state=predicted["state"], attributes=predicted["attributes"])
        if action.service in ("turn_on", "toggle"):
            any_on = current.state not in OFF_STATES
        elif action.service in _STATE_SETTERS or "hvac_mode" in action.data:
            any_on = False
    attributes = {
        key: current.attributes[key]
        for key in _TOLERANCE
        if _number(current.attributes.get(key))
        and current.attributes.get(key) != entity.attributes.get(key)
    }
    moving = {_MOVING[current.state]} if current.state in _MOVING else set()
    if current.state.startswith("armed_"):
        moving |= {"arming", "pending"}  # the alarm's exit delay
    accepted: set[str] = set()
    if entity.domain == "lock" and actions[-1].service == "open":
        if entity.state == "unlocked":
            return None  # many locks go back to "unlocked" at once: nothing shows
        accepted.add("unlocked")
    if "current_position" in attributes:
        old = entity.attributes.get("current_position")
        target = attributes["current_position"]
        if not _number(old):
            moving = {"opening", "closing"}
        elif target != old:
            moving = {"opening" if target > old else "closing"}
    return Expectation(
        current.state, attributes, any_on, frozenset(moving), accepted=frozenset(accepted)
    )


def check(entity: Entity | None, exp: Expectation) -> Status | None:
    """DONE or MOVING if the entity reacted as expected; None if not yet."""
    if entity is None:
        return None
    if exp.changed_from is not None:
        return Status.DONE if entity.state != exp.changed_from else None
    if exp.leaves:
        still = entity.state not in exp.leaves | {"unavailable", "unknown"}
        return Status.DONE if still else None
    if exp.any_on:
        state_ok = entity.state not in _NOT_ON
    elif exp.state in OFF_STATES:
        state_ok = entity.state in OFF_STATES
    else:
        state_ok = entity.state == exp.state or entity.state in exp.accepted
    attributes_ok = all(
        _number(entity.attributes.get(key))
        and abs(entity.attributes[key] - value) <= _TOLERANCE[key]
        for key, value in exp.attributes.items()
    )
    if state_ok and attributes_ok:
        return Status.DONE
    if entity.state in exp.moving:
        return Status.MOVING
    return None


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
