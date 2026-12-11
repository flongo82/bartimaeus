"""Undo and the execution report, as the dialog sees them."""

from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.agent import AgentReply
from bartimaeus.dialog import DRY_RUN_OUTCOME, Session, is_undo_request
from bartimaeus.execution import EntityResult, ExecutionReport, SimulatedExecutor, Status
from bartimaeus.ha.catalog import Catalog, build_catalog
from bartimaeus.languages import get_language
from bartimaeus.plan import Action, Plan
from bartimaeus.policy import Outcome, load_policy
from tests.conftest import raw_from
from tests.test_dialog import CLOSE_KITCHEN, LIGHT_ON, Clock, make_brain

IT = get_language("it")
EN = get_language("en")

RELAXED = replace(load_policy(), always_confirm=False)


@pytest.fixture
def clock() -> Clock:
    return Clock()


def simulated(catalog: Catalog) -> SimulatedExecutor:
    return SimulatedExecutor(lambda: catalog)


@pytest.mark.parametrize(
    ("text", "undo"),
    [
        ("annulla", True),
        ("Annulla!", True),
        ("annulla l'ultima azione", True),
        ("Bartimeus, torna indietro per favore", True),
        ("rimetti com'era", True),
        ("A nulla.", True),  # how Canary writes it
        ("nulla.", True),  # when the audio starts right on the "a"
        ("Da nulla.", True),  # the same, heard with a "d"
        ("Dannule.", True),  # and so
        ("è una cosa da nulla", False),
        ("non serve a nulla", False),
        ("non fare nulla", False),
        ("annulla e accendi la luce", False),
        ("annulla la scena buonanotte", False),
        ("chiudi la tapparella", False),
    ],
)
def test_undo_requests(text: str, undo: bool) -> None:
    assert is_undo_request(text, IT) is undo


async def test_undo_restores_after_confirmation(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(catalog, simulated(catalog), clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")
    await brain.handle(session, "sì")
    assert catalog.entities["cover.tapparella_cucina"].state == "closed"

    turn = await brain.handle(session, "annulla")

    assert turn.kind == "undo"
    assert turn.speech == (
        "Per annullare l'ultimo comando: porto Tapparella cucina all'80%. Confermi?"
    )
    assert turn.outcome == "confirm"
    assert agent.heard == ["chiudi la tapparella della cucina"]  # no LLM to undo

    turn = await brain.handle(session, "sì")

    assert turn.executed
    assert turn.speech == "Fatto: ho portato Tapparella cucina all'80%."
    kitchen = catalog.entities["cover.tapparella_cucina"]
    assert (kitchen.state, kitchen.attributes["current_position"]) == ("open", 80)
    # An undo is not undone.
    turn = await brain.handle(session, "annulla")
    assert turn.speech == "Non ho niente da annullare."


async def test_undo_runs_at_once_where_the_command_did(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adult")
    turn = await brain.handle(session, "accendi la luce della cucina")
    assert turn.executed  # green, no confirmation

    turn = await brain.handle(session, "annulla")

    assert turn.decision is not None and turn.decision.outcome is Outcome.EXECUTE
    assert turn.speech == "Fatto: ho spento Luce cucina."
    assert (turn.kind, turn.outcome) == ("undo", "executed")
    assert not turn.awaiting_reply
    assert session.pending is None
    assert catalog.entities["light.cucina"].state == "off"
    # Without the agent, and an undo is not undone.
    assert agent.heard == ["accendi la luce della cucina"]
    turn = await brain.handle(session, "annulla")
    assert turn.speech == IT.nothing_to_undo


async def test_undo_still_asks_where_the_command_did(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=CLOSE_KITCHEN), policy=RELAXED
    )
    session = Session(role="adult")
    turn = await brain.handle(session, "chiudi la tapparella della cucina")
    assert turn.awaiting_reply  # yellow: asked even when green actions are not
    await brain.handle(session, "sì")

    turn = await brain.handle(session, "annulla")

    assert turn.speech.startswith("Per annullare l'ultimo comando: ")
    assert turn.speech.endswith("Confermi?")
    assert turn.outcome == "confirm"
    assert turn.awaiting_reply


async def test_undo_of_a_lock_needs_the_second_factor(house: dict[str, Any], clock: Clock) -> None:
    catalog = build_catalog(raw_from(house, exposure="all"))
    door = catalog.entities["lock.porta_ingresso"]
    catalog.update_state(door.entity_id, {"state": "unlocked", "attributes": door.attributes})
    lock = Plan((Action("lock", "lock", ("lock.porta_ingresso",)),))
    approvals: list[str] = []

    async def second_factor(plan: Plan, description: str) -> bool:
        approvals.append(description)
        return False

    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=lock), second_factor=second_factor
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi a chiave la porta")
    await brain.handle(session, "sì")
    assert catalog.entities["lock.porta_ingresso"].state == "locked"

    turn = await brain.handle(session, "annulla")
    assert turn.outcome == "confirm_second_factor"
    assert "servirà anche il secondo fattore" in turn.speech

    turn = await brain.handle(session, "sì")
    assert approvals == ["Sblocco Porta ingresso"]
    assert not turn.executed
    assert catalog.entities["lock.porta_ingresso"].state == "locked"


async def test_undo_is_denied_by_role(house: dict[str, Any], clock: Clock) -> None:
    catalog = build_catalog(raw_from(house, exposure="all"))
    door = catalog.entities["lock.porta_ingresso"]
    catalog.update_state(door.entity_id, {"state": "unlocked", "attributes": door.attributes})
    lock = Plan((Action("lock", "lock", ("lock.porta_ingresso",)),))
    brain, _ = make_brain(catalog, simulated(catalog), clock, AgentReply(plan=lock))
    session = Session(role="adult")
    await brain.handle(session, "chiudi a chiave la porta")
    await brain.handle(session, "sì")

    session.role = "teen"
    turn = await brain.handle(session, "annulla")

    assert turn.outcome == "denied"
    assert turn.speech.startswith("Non posso farlo:")


async def test_nothing_to_undo(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(catalog, simulated(catalog), clock)
    turn = await brain.handle(Session(role="adult"), "annulla")
    assert turn.speech == "Non ho niente da annullare."
    assert turn.outcome == "reply"
    assert agent.heard == []


async def test_undo_expires(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adult")
    await brain.handle(session, "accendi la luce della cucina")
    clock.now += 601

    turn = await brain.handle(session, "annulla")

    assert turn.speech.startswith("È passato troppo tempo")
    assert session.last_execution is None


async def test_already_as_before(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adult")
    await brain.handle(session, "accendi la luce della cucina")
    light = catalog.entities["light.cucina"]
    catalog.update_state(light.entity_id, {"state": "off", "attributes": light.attributes})

    turn = await brain.handle(session, "annulla")

    assert turn.speech == "È già tutto com'era prima."


async def test_undo_while_confirming_only_cancels(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog,
        simulated(catalog),
        clock,
        AgentReply(plan=LIGHT_ON),
        AgentReply(plan=CLOSE_KITCHEN),
        policy=RELAXED,
    )
    session = Session(role="adult")
    await brain.handle(session, "accendi la luce della cucina")  # executed
    await brain.handle(session, "chiudi la tapparella della cucina")  # asks to confirm

    turn = await brain.handle(session, "annulla")

    assert turn.speech == "Va bene, non faccio niente."
    assert catalog.entities["light.cucina"].state == "on"  # the earlier command stays


async def test_the_agent_hears_about_the_undo(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adult")
    await brain.handle(session, "accendi la luce della cucina")
    await brain.handle(session, "annulla")

    notes = session.conversation.take_notes()

    assert notes == [
        {
            "type": "text",
            "text": "(Already handled, not a request: the user asked to undo the last "
            f"command. {DRY_RUN_OUTCOME})",
        }
    ]
    # The outcome of the agent's plan stays its own.
    [result] = session.conversation.take_pending_results()
    assert result["content"] == DRY_RUN_OUTCOME


class TroubledExecutor:
    """Runs for real (pretend), but the blind does not respond."""

    dry_run = False

    async def execute(self, plan: Plan) -> ExecutionReport:
        return ExecutionReport(
            (
                EntityResult("light.cucina", "Luce cucina", Status.DONE, "off", "on"),
                EntityResult(
                    "cover.tapparella_cucina", "Tapparella cucina", Status.NO_RESPONSE, "open"
                ),
            ),
            dry_run=False,
        )


async def test_problems_are_said_and_told_to_the_agent(catalog: Catalog, clock: Clock) -> None:
    plan = Plan(LIGHT_ON.actions + CLOSE_KITCHEN.actions)
    brain, _ = make_brain(catalog, TroubledExecutor(), clock, AgentReply(plan=plan))
    session = Session(role="adult")
    await brain.handle(session, "luce accesa e tapparella giù")

    turn = await brain.handle(session, "sì")

    assert turn.speech == (
        "C'è un problema: Tapparella cucina non ha risposto. Il resto l'ho fatto: Luce cucina."
    )
    [result] = session.conversation.take_pending_results()
    assert result["content"] == "Partly executed: Tapparella cucina non ha risposto."


class FailingExecutor:
    """HA refuses the command: nothing changed."""

    dry_run = False

    async def execute(self, plan: Plan) -> ExecutionReport:
        return ExecutionReport(
            (EntityResult("light.cucina", "Luce cucina", Status.FAILED, "off", "off"),),
            dry_run=False,
            error="home_assistant_error: unreachable",
            sent=1,
        )


async def test_a_total_failure_is_not_an_execution(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, FailingExecutor(), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adult")

    turn = await brain.handle(session, "accendi la luce della cucina")

    assert turn.outcome == "failed"
    assert turn.speech == "C'è un problema: non sono riuscito a comandare Luce cucina."
    [result] = session.conversation.take_pending_results()
    assert result["content"] == "Not executed: non sono riuscito a comandare Luce cucina."


class LockingExecutor:
    dry_run = False

    async def execute(self, plan: Plan) -> ExecutionReport:
        return ExecutionReport(
            (
                EntityResult(
                    "cover.basculante_garage",
                    "Basculante garage",
                    Status.MOVING,
                    "open",
                    "closing",
                    delicate=True,
                ),
            ),
            dry_run=False,
        )


async def test_a_garage_still_moving_is_mentioned(catalog: Catalog, clock: Clock) -> None:
    close = Plan((Action("cover", "close_cover", ("cover.basculante_garage",)),))

    async def approve(plan: Plan, description: str) -> bool:
        return True

    brain, _ = make_brain(
        catalog, LockingExecutor(), clock, AgentReply(plan=close), second_factor=approve
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi il garage")

    turn = await brain.handle(session, "sì")

    assert turn.speech == (
        "Fatto: ho chiuso Basculante garage. "
        "Basculante garage non ha ancora finito: controlla che arrivi in fondo."
    )


class StopsAfterFirst:
    """Runs the first action (on the simulated house), then HA refuses the second."""

    dry_run = False

    def __init__(self, catalog: Catalog) -> None:
        self.simulated = SimulatedExecutor(lambda: catalog)

    async def execute(self, plan: Plan) -> ExecutionReport:
        first = await self.simulated.execute(Plan(plan.actions[:1]))
        failed = EntityResult(
            "cover.tapparella_cucina", "Tapparella cucina", Status.FAILED, "open", "open"
        )
        return ExecutionReport((*first.results, failed), dry_run=False, sent=2)


async def test_undo_only_covers_what_was_sent(catalog: Catalog, clock: Clock) -> None:
    plan = Plan(
        (
            Action("light", "turn_on", ("light.cucina",)),
            Action("cover", "close_cover", ("cover.tapparella_cucina",)),
            Action("switch", "turn_off", ("switch.presa_caldaia",)),
        )
    )
    brain, _ = make_brain(catalog, StopsAfterFirst(catalog), clock, AgentReply(plan=plan))
    session = Session(role="adult")
    await brain.handle(session, "luce, tapparella e caldaia")
    await brain.handle(session, "sì")
    # Meanwhile someone turns the boiler off by hand: nothing to do with Bartimaeus.
    boiler = catalog.entities["switch.presa_caldaia"]
    catalog.update_state(boiler.entity_id, {"state": "off", "attributes": boiler.attributes})

    turn = await brain.handle(session, "annulla")

    assert turn.plan is not None
    assert turn.plan.entity_ids == ("light.cucina",)


# --- In English ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "undo"),
    [
        ("undo", True),
        ("Undo that!", True),
        ("undo the last command", True),
        ("Bartimaeus, put it back as it was, please", True),
        ("go back", True),
        ("undo and turn on the light", False),
        ("undo the goodnight scene", False),
        ("close the blind", False),
        ("annulla", False),
    ],
)
def test_undo_requests_in_english(text: str, undo: bool) -> None:
    assert is_undo_request(text, EN) is undo


async def test_english_undo(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=CLOSE_KITCHEN), language=EN
    )
    session = Session(role="adult")
    await brain.handle(session, "close the kitchen blind")
    turn = await brain.handle(session, "yes")
    assert turn.speech == "Done: I closed Tapparella cucina."

    turn = await brain.handle(session, "undo that")

    assert (turn.kind, turn.outcome) == ("undo", "confirm")
    assert turn.speech == (
        "To undo the last command: I'll set Tapparella cucina to 80%. Shall I go ahead?"
    )
    assert agent.heard == ["close the kitchen blind"]

    turn = await brain.handle(session, "go ahead")

    assert turn.executed
    assert turn.speech == "Done: I set Tapparella cucina to 80%."
    assert catalog.entities["cover.tapparella_cucina"].state == "open"
    turn = await brain.handle(session, "undo")
    assert turn.speech == "I have nothing to undo."


async def test_english_problems_are_said(catalog: Catalog, clock: Clock) -> None:
    plan = Plan(LIGHT_ON.actions + CLOSE_KITCHEN.actions)
    brain, _ = make_brain(catalog, TroubledExecutor(), clock, AgentReply(plan=plan), language=EN)
    session = Session(role="adult")
    await brain.handle(session, "light on and blind down")

    turn = await brain.handle(session, "yes")

    assert turn.speech == (
        "There's a problem: Tapparella cucina didn't respond. I did the rest: Luce cucina."
    )
    [result] = session.conversation.take_pending_results()
    assert result["content"] == "Partly executed: Tapparella cucina didn't respond."


async def test_undo_leaves_alone_what_someone_else_changed(catalog: Catalog, clock: Clock) -> None:
    set_temperature = Plan(
        (Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 22}),)
    )
    thermostat = catalog.entities["climate.termostato"]
    catalog.update_state(
        thermostat.entity_id,
        {"state": "heat", "attributes": {**thermostat.attributes, "temperature": 21}},
    )
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=set_temperature), policy=RELAXED
    )
    session = Session(role="adult")
    await brain.handle(session, "metti il riscaldamento a 22 gradi")
    await brain.handle(session, "sì")
    assert catalog.entities["climate.termostato"].attributes["temperature"] == 22
    # Someone else then switches it to cooling, and later changes the temperature too.
    thermostat = catalog.entities["climate.termostato"]
    catalog.update_state(
        thermostat.entity_id, {"state": "cool", "attributes": thermostat.attributes}
    )

    turn = await brain.handle(session, "annulla")

    # Only the temperature Bartimaeus set goes back; the mode stays cooling.
    assert turn.plan is not None
    assert turn.plan.actions == (
        Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 21}),
    )
    await brain.handle(session, "no")

    thermostat = catalog.entities["climate.termostato"]
    catalog.update_state(
        thermostat.entity_id,
        {"state": "cool", "attributes": {**thermostat.attributes, "temperature": 24}},
    )
    turn = await brain.handle(session, "annulla")

    assert turn.plan is None
    assert turn.speech == (
        "Non riporto indietro Termostato di casa: "
        "dopo il mio comando qualcun altro ci ha messo mano."
    )
