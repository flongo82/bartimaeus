import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.execution import (
    DryRunExecutor,
    ExecutionReport,
    HAExecutor,
    Status,
    check,
    expectation,
)
from bartimaeus.ha.catalog import Catalog, Entity, build_catalog
from bartimaeus.ha.client import HAClient, HACommandError
from bartimaeus.ha.loader import CatalogManager
from bartimaeus.plan import Action, Plan
from bartimaeus.simulation import simulate
from tests.conftest import raw_from
from tests.fake_ha import FakeHomeAssistant

# Come reagisce la casa finta a un servizio: entity_id -> nuovo stato (o None: nessuna reazione).
Reaction = Callable[[str, Action], Mapping[str, Any] | None]


class FakeServices:
    """HA finto minimale: riceve call_service e aggiorna il catalogo come farebbero gli eventi."""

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
            raise HACommandError("home_assistant_error", f"{key} non riuscito")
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
    assert report.problems() == []


async def test_a_moving_shutter_counts_as_a_reaction(catalog: Catalog) -> None:
    def starts_closing(entity_id: str, action: Action) -> Mapping[str, Any]:
        entity = catalog.entities[entity_id]
        return {"state": "closing", "attributes": dict(entity.attributes)}

    services = FakeServices(catalog, starts_closing)
    plan = Plan((Action("cover", "close_cover", ("cover.tapparella_cucina",)),))

    report = await executor_for(catalog, services, verify_timeout=5).execute(plan)

    # Non aspetta i 5 secondi: la tapparella si muove nella direzione giusta.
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
            Action("light", "turn_off", ("light.plafoniera_soggiorno",)),
            Action("cover", "close_cover", ("cover.tapparella_cucina",)),
        )
    )

    report = await executor_for(catalog, services).execute(plan)

    assert statuses(report) == {
        "light.plafoniera_soggiorno": Status.NO_RESPONSE,
        "cover.tapparella_cucina": Status.NO_RESPONSE,
    }
    assert report.problems() == ["Plafoniera soggiorno e Tapparella cucina non hanno risposto"]


async def test_already_in_the_wanted_state_is_done_at_once(catalog: Catalog) -> None:
    services = FakeServices(catalog, lambda entity_id, action: None)
    plan = Plan((Action("light", "turn_off", ("light.cucina",)),))  # già spenta

    report = await executor_for(catalog, services, verify_timeout=5).execute(plan)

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
    assert report.error == "home_assistant_error: cover.close_cover non riuscito"
    assert report.problems() == [
        "non sono riuscito a comandare Tapparella cucina",
        "per questo mi sono fermato e non ho toccato Presa caldaia",
    ]
    assert not report.ok
    assert catalog.entities["switch.presa_caldaia"].state == "on"


async def test_a_call_that_never_returns_is_uncertain(catalog: Catalog) -> None:
    services = FakeServices(catalog, lambda entity_id, action: None)
    services.hang_on.add("light.turn_off")
    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno",)),))

    report = await executor_for(catalog, services, call_timeout=0.05).execute(plan)

    assert statuses(report) == {"light.plafoniera_soggiorno": Status.UNCERTAIN}
    assert report.error == "nessuna risposta da Home Assistant"
    assert report.problems() == [
        "Home Assistant non ha risposto, quindi non so se Plafoniera soggiorno abbia ricevuto "
        "il comando"
    ]


async def test_a_dropped_connection_is_uncertain_not_a_crash(catalog: Catalog) -> None:
    class Dropping(FakeServices):
        async def command(self, command_type: str, **payload: Any) -> Any:
            raise ConnectionResetError("chiusa")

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
    assert report.problems() == []


async def test_unpredictable_services_are_not_verified(catalog: Catalog) -> None:
    services = FakeServices(catalog, lambda entity_id, action: None)
    plan = Plan((Action("cover", "stop_cover", ("cover.tapparella_cucina",)),))

    report = await executor_for(catalog, services, verify_timeout=5).execute(plan)

    assert statuses(report) == {"cover.tapparella_cucina": Status.UNVERIFIED}
    assert report.ok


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
        "light.cucina": Status.DONE,  # acceso dalla prima azione, non "non toccato"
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
            raise HACommandError("home_assistant_error", "Luce cucina non raggiungibile")

    plan = Plan((Action("light", "turn_off", ("light.plafoniera_soggiorno", "light.comodino")),))
    lamp = catalog.entities["light.comodino"]
    catalog.update_state(lamp.entity_id, {"state": "on", "attributes": dict(lamp.attributes)})

    report = await executor_for(catalog, HalfDone(catalog)).execute(plan)

    assert statuses(report) == {
        "light.plafoniera_soggiorno": Status.DONE,
        "light.comodino": Status.FAILED,
    }


async def test_a_delicate_entity_still_moving_is_mentioned(casa: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(casa, exposure="all"))
    door = catalog.entities["lock.porta_ingresso"]
    catalog.update_state(door.entity_id, {"state": "unlocked", "attributes": door.attributes})

    def locking(entity_id: str, action: Action) -> Mapping[str, Any]:
        return {"state": "locking", "attributes": dict(catalog.entities[entity_id].attributes)}

    plan = Plan((Action("lock", "lock", ("lock.porta_ingresso",)),))

    report = await executor_for(catalog, FakeServices(catalog, locking)).execute(plan)

    assert statuses(report) == {"lock.porta_ingresso": Status.MOVING}
    assert report.ok
    assert report.notes() == ["Porta ingresso non ha ancora finito: controlla che arrivi in fondo"]


# --- Attese -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("entity_id", "services", "actual", "status"),
    [
        # Acceso, poi un'altra azione: basta che sia acceso, in qualunque modo.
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
    lamp = catalog.entities["light.plafoniera_soggiorno"]  # già accesa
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
    kitchen = catalog.entities["cover.tapparella_cucina"]  # aperta all'80%
    exp = expectation(kitchen, [Action("cover", service, ("cover.tapparella_cucina",), data)])
    assert exp is not None
    assert exp.moving == moving


# --- Con il protocollo vero, attraverso il client WebSocket -------------------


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
