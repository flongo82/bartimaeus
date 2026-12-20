import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.execution import (
    DryRunExecutor,
    EntityResult,
    ExecutionReport,
    HAExecutor,
    Status,
    check,
    expectation,
)
from bartimaeus.ha.catalog import Catalog, Entity, build_catalog
from bartimaeus.ha.client import HAClient, HACommandError
from bartimaeus.ha.loader import CatalogManager
from bartimaeus.languages import get_language
from bartimaeus.plan import Action, Plan
from bartimaeus.simulation import simulate
from tests.conftest import raw_from
from tests.fake_ha import FakeHomeAssistant

IT = get_language("it")

# How the fake house reacts to a service: entity_id -> new state (or None: no reaction).
Reaction = Callable[[str, Action], Mapping[str, Any] | None]


class FakeServices:
    """Minimal fake HA: receives call_service and updates the catalog as the events would."""

    def __init__(self, catalog: Catalog, reaction: Reaction | None = None) -> None:
        self.catalog = catalog
        self.calls: list[dict[str, Any]] = []
        self.reaction = reaction or self.simulated
        self.fail_on: set[str] = set()
        self.hang_on: set[str] = set()

    def simulated(self, entity_id: str, action: Action) -> Mapping[str, Any] | None:
        return simulate(self.catalog.entities[entity_id], action)

    async def command(self, command_type: str, **payload: Any) -> Any:
        assert command_type == "call_service"
        self.calls.append(payload)
        key = f"{payload['domain']}.{payload['service']}"
        if key in self.hang_on:
            await asyncio.sleep(10)
        if key in self.fail_on:
            raise HACommandError("home_assistant_error", f"{key} failed")
        action = Action(
            payload["domain"],
            payload["service"],
            tuple(payload["target"]["entity_id"]),
            payload["service_data"],
        )
        for entity_id in action.entity_ids:
            new = self.reaction(entity_id, action)
            if new is not None:
                self.catalog.update_state(entity_id, new)
        return {"context": {"id": "ctx"}, "response": None}


def executor_for(catalog: Catalog, services: FakeServices, **kwargs: Any) -> HAExecutor:
    kwargs.setdefault("verify_timeout", 0.2)
    kwargs.setdefault("poll_interval", 0.01)
    return HAExecutor(services, lambda: catalog, **kwargs)


def statuses(report: ExecutionReport) -> dict[str, Status]:
    return {r.entity_id: r.status for r in report.results}


async def test_calls_the_service_and_verifies(catalog: Catalog) -> None:
    services = FakeServices(catalog)
    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno",)),))

    report = await executor_for(catalog, services).execute(plan)

    assert services.calls == [
        {
            "domain": "light",
            "service": "turn_off",
            "service_data": {},
            "target": {"entity_id": ["light.plafoniera_soggiorno"]},
        }
    ]
    [result] = report.results
    assert (result.status, result.before, result.after) == (Status.DONE, "on", "off")
    assert result.name == "Plafoniera soggiorno"
    assert report.ok
    assert not report.dry_run
    assert report.problems(IT) == []


async def test_a_moving_shutter_counts_as_a_reaction(catalog: Catalog) -> None:
    def starts_closing(entity_id: str, action: Action) -> Mapping[str, Any]:
        entity = catalog.entities[entity_id]
        return {"state": "closing", "attributes": dict(entity.attributes)}

    services = FakeServices(catalog, starts_closing)
    plan = Plan((Action("cover", "close_cover", ("cover.tapparella_cucina",)),))

    report = await executor_for(catalog, services, verify_timeout=5).execute(plan)

    # It does not wait the 5 seconds: the blind is moving the right way.
    assert statuses(report) == {"cover.tapparella_cucina": Status.MOVING}
    assert report.ok


async def test_moving_the_wrong_way_is_not_a_reaction(catalog: Catalog) -> None:
    def opens(entity_id: str, action: Action) -> Mapping[str, Any]:
        entity = catalog.entities[entity_id]
        return {"state": "opening", "attributes": dict(entity.attributes)}

    services = FakeServices(catalog, opens)
    plan = Plan(
        (Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 20}),)
    )

    report = await executor_for(catalog, services).execute(plan)

    assert statuses(report) == {"cover.tapparella_cucina": Status.NO_RESPONSE}


async def test_no_reaction_is_reported(catalog: Catalog) -> None:
    services = FakeServices(catalog, lambda entity_id, action: None)
    plan = Plan(
        (
            Action(
                "light",
                "turn_off",
                ("light.plafoniera_soggiorno", "light.comodino", "light.cucina"),
            ),
        )
    )
    catalog.update_state("light.cucina", {"state": "on", "attributes": {}})
    catalog.update_state("light.comodino", {"state": "on", "attributes": {}})

    report = await executor_for(catalog, services).execute(plan)

    assert set(statuses(report).values()) == {Status.NO_RESPONSE}
    assert report.problems(IT) == [
        "Plafoniera soggiorno, Lampada comodino e Luce cucina non hanno risposto"
    ]


async def test_a_device_that_does_not_react_stops_the_plan(catalog: Catalog) -> None:
    # The next action may depend on this one: turning on the kitchen light and
    # turning off the ceiling light must not leave the room dark.
    def only_the_ceiling_light(entity_id: str, action: Action) -> Mapping[str, Any] | None:
        if entity_id == "light.cucina":
            return None
        return simulate(catalog.entities[entity_id], action)

    services = FakeServices(catalog, only_the_ceiling_light)
    plan = Plan(
        (
            Action("light", "turn_on", ("light.cucina",)),
            Action("light", "turn_off", ("light.plafoniera_soggiorno",)),
        )
    )

    report = await executor_for(catalog, services).execute(plan)

    assert [c["service"] for c in services.calls] == ["turn_on"]
    assert statuses(report) == {
        "light.cucina": Status.NO_RESPONSE,
        "light.plafoniera_soggiorno": Status.SKIPPED,
    }
    assert report.sent == 1
    assert [dict(step.statuses) for step in report.steps] == [
        {"light.cucina": Status.NO_RESPONSE},
        {"light.plafoniera_soggiorno": Status.SKIPPED},
    ]
    assert catalog.entities["light.plafoniera_soggiorno"].state == "on"
    assert not report.worked


async def test_each_action_is_verified_before_the_next(catalog: Catalog) -> None:
    seen: list[str] = []

    class Watching(FakeServices):
        async def command(self, command_type: str, **payload: Any) -> Any:
            # When the second command goes out, the first has already been seen working.
            seen.append(catalog.entities["light.cucina"].state)
            return await super().command(command_type, **payload)

    plan = Plan(
        (
            Action("light", "turn_on", ("light.cucina",)),
            Action("light", "turn_off", ("light.plafoniera_soggiorno",)),
        )
    )

    report = await executor_for(catalog, Watching(catalog)).execute(plan)

    assert seen == ["off", "on"]
    assert report.ok


async def test_already_in_the_wanted_state_is_already_at_once(catalog: Catalog) -> None:
    services = FakeServices(catalog, lambda entity_id, action: None)
    plan = Plan((Action("light", "turn_off", ("light.cucina",)),))  # already off

    report = await executor_for(catalog, services, verify_timeout=5).execute(plan)

    assert statuses(report) == {"light.cucina": Status.ALREADY}
    assert report.ok


async def test_a_refusal_on_a_device_already_as_requested_is_not_done(catalog: Catalog) -> None:
    services = FakeServices(catalog)
    services.fail_on.add("light.turn_off")
    plan = Plan((Action("light", "turn_off", ("light.cucina",)),))  # already off

    report = await executor_for(catalog, services).execute(plan)

    # Not "done": nothing was done. But the light is off, as asked.
    assert statuses(report) == {"light.cucina": Status.ALREADY}
    assert report.error == "home_assistant_error: light.turn_off failed"
    assert report.problems(IT) == []


async def test_a_device_changed_by_one_action_is_done_even_if_already_for_another(
    catalog: Catalog,
) -> None:
    services = FakeServices(catalog)
    plan = Plan(
        (
            Action("light", "turn_off", ("light.cucina",)),  # already off
            Action("light", "turn_on", ("light.cucina",)),
        )
    )

    report = await executor_for(catalog, services).execute(plan)

    assert [dict(step.statuses) for step in report.steps] == [
        {"light.cucina": Status.ALREADY},
        {"light.cucina": Status.DONE},
    ]
    assert statuses(report) == {"light.cucina": Status.DONE}


async def test_stops_at_the_first_error_and_says_what_it_did_not_do(catalog: Catalog) -> None:
    services = FakeServices(catalog)
    services.fail_on.add("cover.close_cover")
    plan = Plan(
        (
            Action("light", "turn_off", ("light.plafoniera_soggiorno",)),
            Action("cover", "close_cover", ("cover.tapparella_cucina",)),
            Action("switch", "turn_off", ("switch.presa_caldaia",)),
        )
    )

    report = await executor_for(catalog, services).execute(plan)

    assert [c["service"] for c in services.calls] == ["turn_off", "close_cover"]
    assert statuses(report) == {
        "light.plafoniera_soggiorno": Status.DONE,
        "cover.tapparella_cucina": Status.FAILED,
        "switch.presa_caldaia": Status.SKIPPED,
    }
    assert report.error == "home_assistant_error: cover.close_cover failed"
    assert report.problems(IT) == [
        "non sono riuscito a comandare Tapparella cucina",
        "per questo mi sono fermato e non ho toccato Presa caldaia",
    ]
    assert not report.ok
    assert catalog.entities["switch.presa_caldaia"].state == "on"


def test_status_values_are_the_ones_in_the_audit_log() -> None:
    assert [status.value for status in Status] == [
        "done",
        "moving",
        "already",
        "unverified",
        "no_response",
        "failed",
        "uncertain",
        "skipped",
        "dry_run",
    ]


def test_the_report_speaks_the_language_asked_for() -> None:
    def result(entity_id: str, name: str, status: Status, **kwargs: Any) -> EntityResult:
        return EntityResult(entity_id, name, status, **kwargs)

    report = ExecutionReport(
        (
            result("cover.garage", "Garage door", Status.MOVING, delicate=True),
            result("cover.gate", "Gate", Status.MOVING, delicate=True),
            result("cover.kitchen", "Kitchen blind", Status.MOVING),
            result("light.kitchen", "Kitchen light", Status.FAILED),
            result("light.hall", "Hall light", Status.UNCERTAIN),
            result("light.porch", "Porch light", Status.NO_RESPONSE),
            result("switch.fan", "Fan", Status.SKIPPED),
        ),
        dry_run=False,
    )
    english = get_language("en")

    assert report.problems(english) == [
        "I couldn't control Kitchen light",
        "Home Assistant didn't answer, so I don't know whether Hall light got the command",
        "Porch light didn't respond",
        "so I stopped and didn't touch Fan",
    ]
    # Only delicate entities are mentioned: a blind on its way is no news.
    assert report.notes(english) == [
        "Garage door and Gate haven't finished moving yet: check that they get all the way"
    ]
    assert report.notes(IT) == [
        "Garage door e Gate non hanno ancora finito: controlla che arrivino in fondo"
    ]


async def test_a_call_that_never_returns_is_uncertain(catalog: Catalog) -> None:
    services = FakeServices(catalog, lambda entity_id, action: None)
    services.hang_on.add("light.turn_off")
    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno",)),))

    report = await executor_for(catalog, services, call_timeout=0.05).execute(plan)

    assert statuses(report) == {"light.plafoniera_soggiorno": Status.UNCERTAIN}
    assert report.error == "no answer from Home Assistant"
    assert report.problems(IT) == [
        "Home Assistant non ha risposto, quindi non so se Plafoniera soggiorno abbia ricevuto "
        "il comando"
    ]


async def test_a_dropped_connection_is_uncertain_not_a_crash(catalog: Catalog) -> None:
    class Dropping(FakeServices):
        async def command(self, command_type: str, **payload: Any) -> Any:
            raise ConnectionResetError("closed")

    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno",)),))

    report = await executor_for(catalog, Dropping(catalog)).execute(plan)

    assert statuses(report) == {"light.plafoniera_soggiorno": Status.UNCERTAIN}
    assert report.sent == 1


async def test_a_timed_out_command_that_worked_anyway_is_done(catalog: Catalog) -> None:
    class SlowButDone(FakeServices):
        async def command(self, command_type: str, **payload: Any) -> Any:
            light = self.catalog.entities["light.plafoniera_soggiorno"]
            self.catalog.update_state(light.entity_id, {"state": "off", "attributes": {}})
            await asyncio.sleep(10)

    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno",)),))

    report = await executor_for(catalog, SlowButDone(catalog), call_timeout=0.05).execute(plan)

    assert statuses(report) == {"light.plafoniera_soggiorno": Status.DONE}
    assert report.problems(IT) == []


async def test_unpredictable_services_are_not_verified(catalog: Catalog) -> None:
    services = FakeServices(catalog, lambda entity_id, action: None)
    # The slats' angle: the state does not show it.
    plan = Plan((Action("cover", "stop_cover_tilt", ("cover.tapparella_cucina",)),))

    report = await executor_for(catalog, services, verify_timeout=5).execute(plan)

    assert statuses(report) == {"cover.tapparella_cucina": Status.UNVERIFIED}
    # It went out without errors, but nobody saw it work.
    assert report.worked
    assert not report.ok
    assert report.problems(IT) == []


async def test_a_scene_is_done_when_its_state_changes(catalog: Catalog) -> None:
    def activated(entity_id: str, action: Action) -> Mapping[str, Any]:
        entity = catalog.entities[entity_id]
        return {"state": "2026-12-07T21:00:00+00:00", "attributes": dict(entity.attributes)}

    services = FakeServices(catalog, activated)
    plan = Plan((Action("scene", "turn_on", ("scene.buonanotte",)),))

    report = await executor_for(catalog, services).execute(plan)

    assert statuses(report) == {"scene.buonanotte": Status.DONE}


async def test_dry_run_executes_nothing(catalog: Catalog) -> None:
    executor = DryRunExecutor(lambda: catalog)
    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno",)),))

    report = await executor.execute(plan)

    assert executor.executed == [plan]
    assert report.dry_run
    assert [(r.status, r.before, r.after) for r in report.results] == [(Status.DRY_RUN, "on", "on")]


async def test_an_entity_changed_before_the_error_is_not_untouched(catalog: Catalog) -> None:
    services = FakeServices(catalog)
    services.fail_on.add("cover.close_cover")
    plan = Plan(
        (
            Action("light", "turn_on", ("light.cucina",)),
            Action("cover", "close_cover", ("cover.tapparella_cucina",)),
            Action("light", "turn_off", ("light.cucina", "light.comodino")),
        )
    )

    report = await executor_for(catalog, services).execute(plan)

    assert statuses(report) == {
        "light.cucina": Status.DONE,  # turned on by the first action, not "untouched"
        "cover.tapparella_cucina": Status.FAILED,
        "light.comodino": Status.SKIPPED,
    }
    assert report.sent == 2


async def test_part_of_a_failed_action_may_have_worked(catalog: Catalog) -> None:
    class HalfDone(FakeServices):
        async def command(self, command_type: str, **payload: Any) -> Any:
            light = self.catalog.entities["light.plafoniera_soggiorno"]
            self.catalog.update_state(
                light.entity_id, {"state": "off", "attributes": dict(light.attributes)}
            )
            raise HACommandError("home_assistant_error", "Luce cucina unreachable")

    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno", "light.comodino")),))
    lamp = catalog.entities["light.comodino"]
    catalog.update_state(lamp.entity_id, {"state": "on", "attributes": dict(lamp.attributes)})

    report = await executor_for(catalog, HalfDone(catalog)).execute(plan)

    assert statuses(report) == {
        "light.plafoniera_soggiorno": Status.DONE,
        "light.comodino": Status.FAILED,
    }


async def test_a_delicate_entity_still_moving_is_mentioned(house: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(house, exposure="all"))
    door = catalog.entities["lock.porta_ingresso"]
    catalog.update_state(door.entity_id, {"state": "unlocked", "attributes": door.attributes})

    def locking(entity_id: str, action: Action) -> Mapping[str, Any]:
        return {"state": "locking", "attributes": dict(catalog.entities[entity_id].attributes)}

    plan = Plan((Action("lock", "lock", ("lock.porta_ingresso",)),))

    report = await executor_for(catalog, FakeServices(catalog, locking)).execute(plan)

    assert statuses(report) == {"lock.porta_ingresso": Status.MOVING}
    assert report.ok
    assert report.notes(IT) == [
        "Porta ingresso non ha ancora finito: controlla che arrivi in fondo"
    ]


# --- Expectations -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("entity_id", "services", "actual", "status"),
    [
        # Turned on, then another action: it is enough that it is on, in any way.
        ("climate.termostato", ["turn_on", "set_temperature"], "heat_cool", Status.DONE),
        ("climate.termostato", ["turn_on", "set_hvac_mode"], "heat_cool", None),
        ("switch.presa_caldaia", ["turn_off", "turn_on"], "on", Status.DONE),
        ("switch.presa_caldaia", ["turn_on", "turn_off"], "on", None),
    ],
)
def test_turn_on_followed_by_other_actions(
    catalog: Catalog, entity_id: str, services: list[str], actual: str, status: Status | None
) -> None:
    entity = replace(catalog.entities[entity_id], state="off")
    data = {"set_temperature": {"temperature": 22}, "set_hvac_mode": {"hvac_mode": "heat"}}
    actions = [Action(entity.domain, s, (entity_id,), data.get(s, {})) for s in services]
    exp = expectation(entity, actions)
    assert exp is not None
    assert check(replace(entity, state=actual, attributes={"temperature": 22}), exp) is status


def test_unmodeled_parameters_are_not_verified(catalog: Catalog) -> None:
    lamp = catalog.entities["light.plafoniera_soggiorno"]  # already on
    brightness = Action("light", "turn_on", ("light.plafoniera_soggiorno",), {"brightness": 20})
    transition = Action("light", "turn_on", ("light.plafoniera_soggiorno",), {"transition": 2})
    assert expectation(lamp, [brightness]) is None
    assert expectation(lamp, [transition]) is not None


def test_scripts_are_not_verified_by_state() -> None:
    script = Entity("script.notte", "Notte", state="off")
    assert expectation(script, [Action("script", "turn_on", ("script.notte",))]) is None


def test_alarm_exit_delay_is_a_reaction() -> None:
    alarm = Entity("alarm_control_panel.casa", "Allarme", state="disarmed")
    exp = expectation(alarm, [Action("alarm_control_panel", "alarm_arm_away", (alarm.entity_id,))])
    assert exp is not None
    assert check(replace(alarm, state="arming"), exp) is Status.MOVING
    assert check(replace(alarm, state="armed_away"), exp) is Status.DONE


def test_opening_a_lock_may_end_unlocked() -> None:
    door = Entity("lock.portone", "Portone", state="locked")
    exp = expectation(door, [Action("lock", "open", ("lock.portone",))])
    assert exp is not None
    assert check(replace(door, state="unlocked"), exp) is Status.DONE
    unlocked = replace(door, state="unlocked")
    assert expectation(unlocked, [Action("lock", "open", ("lock.portone",))]) is None


def test_toggling_a_moving_cover_is_not_predicted(catalog: Catalog) -> None:
    moving = replace(catalog.entities["cover.tapparella_cucina"], state="closing")
    assert expectation(moving, [Action("cover", "toggle", (moving.entity_id,))]) is None


STOP = Plan((Action("cover", "stop_cover", ("cover.tapparella_cucina",)),))


async def test_stopping_a_still_blind_finds_it_already_still(catalog: Catalog) -> None:
    services = FakeServices(catalog, lambda entity_id, action: None)

    report = await executor_for(catalog, services).execute(STOP)

    assert statuses(report) == {"cover.tapparella_cucina": Status.ALREADY}


async def test_stopping_a_moving_blind_is_seen(catalog: Catalog) -> None:
    blind = catalog.entities["cover.tapparella_cucina"]
    catalog.entities[blind.entity_id] = replace(blind, state="closing")

    def stops(entity_id: str, action: Action) -> Mapping[str, Any]:
        return {"state": "open", "attributes": dict(blind.attributes)}

    report = await executor_for(catalog, FakeServices(catalog, stops)).execute(STOP)

    assert statuses(report) == {"cover.tapparella_cucina": Status.DONE}


async def test_stopping_a_blind_with_an_assumed_state_is_unverified(catalog: Catalog) -> None:
    # A blind on radio remote control: "open" is only the last command.
    assumed(catalog, "cover.tapparella_cucina")
    services = FakeServices(catalog, lambda entity_id, action: None)

    report = await executor_for(catalog, services).execute(STOP)

    assert services.calls
    assert statuses(report) == {"cover.tapparella_cucina": Status.UNVERIFIED}


def test_any_on_state_satisfies_turn_on(catalog: Catalog) -> None:
    thermostat = catalog.entities["climate.termostato"]
    off = replace(thermostat, state="off")
    exp = expectation(off, [Action("climate", "turn_on", ("climate.termostato",))])
    assert exp is not None
    on_elsewhere = replace(thermostat, state="heat_cool")
    assert check(on_elsewhere, exp) is Status.DONE
    assert check(off, exp) is None


def test_brightness_is_checked_with_tolerance(catalog: Catalog) -> None:
    lamp = catalog.entities["light.comodino"]
    exp = expectation(
        lamp, [Action("light", "turn_on", ("light.comodino",), {"brightness_pct": 40})]
    )
    assert exp is not None
    assert exp.attributes == {"brightness": 102}

    def lit(brightness: int) -> Any:
        return replace(lamp, state="on", attributes={"brightness": brightness})

    assert check(lit(101), exp) is Status.DONE
    assert check(lit(150), exp) is None


@pytest.mark.parametrize(
    ("service", "data", "moving"),
    [
        ("close_cover", {}, {"closing"}),
        ("open_cover", {}, {"opening"}),
        ("set_cover_position", {"position": 90}, {"opening"}),
        ("set_cover_position", {"position": 10}, {"closing"}),
    ],
)
def test_cover_movement_direction(
    catalog: Catalog, service: str, data: dict[str, Any], moving: set[str]
) -> None:
    kitchen = catalog.entities["cover.tapparella_cucina"]  # open at 80%
    exp = expectation(kitchen, [Action("cover", service, ("cover.tapparella_cucina",), data)])
    assert exp is not None
    assert exp.moving == moving


# --- With the real protocol, through the WebSocket client --------------------


async def test_end_to_end_with_events(fake_ha: FakeHomeAssistant, client: HAClient) -> None:
    async def react(message: dict[str, Any]) -> None:
        for entity_id in message["target"]["entity_id"]:
            state = next(s for s in fake_ha.data["states"] if s["entity_id"] == entity_id)
            new = {**state, "state": "off"}
            await fake_ha.send_event(
                "state_changed", {"entity_id": entity_id, "old_state": state, "new_state": new}
            )

    fake_ha.on_service = react
    manager = CatalogManager(client, "assist")
    await manager.start()
    executor = HAExecutor(client, lambda: manager.catalog, verify_timeout=2, poll_interval=0.01)
    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno",)),))

    report = await executor.execute(plan)
    await manager.stop()

    [call] = fake_ha.commands("call_service")
    assert call["domain"] == "light"
    assert call["target"] == {"entity_id": ["light.plafoniera_soggiorno"]}
    assert statuses(report) == {"light.plafoniera_soggiorno": Status.DONE}


# --- States Home Assistant only assumes ----------------------------------------------


def assumed(catalog: Catalog, entity_id: str) -> Catalog:
    entity = catalog.entities[entity_id]
    attributes = {**entity.attributes, "assumed_state": True}
    catalog.entities[entity_id] = replace(entity, attributes=attributes)
    return catalog


async def test_an_assumed_state_is_never_already(catalog: Catalog) -> None:
    assumed(catalog, "light.cucina")
    services = FakeServices(catalog, lambda entity_id, action: None)
    plan = Plan((Action("light", "turn_off", ("light.cucina",)),))  # "off" by the last command

    report = await executor_for(catalog, services).execute(plan)

    # The command goes out, and the user hears it went out, not that it worked.
    assert services.calls
    assert statuses(report) == {"light.cucina": Status.UNVERIFIED}


async def test_an_assumed_state_that_changes_is_not_done_either(catalog: Catalog) -> None:
    assumed(catalog, "light.cucina")
    services = FakeServices(catalog)
    plan = Plan((Action("light", "turn_on", ("light.cucina",)),))

    report = await executor_for(catalog, services).execute(plan)

    assert statuses(report) == {"light.cucina": Status.UNVERIFIED}


async def test_a_refused_command_to_an_assumed_state_is_still_failed(catalog: Catalog) -> None:
    assumed(catalog, "light.cucina")
    services = FakeServices(catalog)
    services.fail_on.add("light.turn_off")
    plan = Plan((Action("light", "turn_off", ("light.cucina",)),))

    report = await executor_for(catalog, services).execute(plan)

    assert statuses(report) == {"light.cucina": Status.FAILED}


def test_a_group_is_assumed_if_a_member_is(catalog: Catalog) -> None:
    member = catalog.entities["light.cucina"]
    group = replace(
        member,
        entity_id="light.tutte",
        name="Tutte le luci",
        attributes={"entity_id": ["light.cucina", "light.tutte"]},  # even pointing at itself
    )
    catalog.entities["light.tutte"] = group
    assert not catalog.assumed(group)

    assumed(catalog, "light.cucina")

    assert catalog.assumed(catalog.entities["light.tutte"])
    assert "assumed: last command sent" in catalog.render_states(["light.tutte"])
