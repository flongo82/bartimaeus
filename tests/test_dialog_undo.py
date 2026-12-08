"""Annulla e resoconto dell'esecuzione, visti dal dialogo."""

from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.agent import AgentReply
from bartimaeus.dialog import Session, is_undo_request
from bartimaeus.execution import EntityResult, ExecutionReport, SimulatedExecutor, Status
from bartimaeus.ha.catalog import Catalog, build_catalog
from bartimaeus.plan import Action, Plan
from bartimaeus.policy import Outcome, load_policy
from tests.conftest import raw_from
from tests.test_dialog import CLOSE_KITCHEN, LIGHT_ON, Clock, make_brain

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
        ("annulla e accendi la luce", False),
        ("annulla la scena buonanotte", False),
        ("chiudi la tapparella", False),
    ],
)
def test_undo_requests(text: str, undo: bool) -> None:
    assert is_undo_request(text) is undo


async def test_undo_restores_after_confirmation(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(catalog, simulated(catalog), clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adulto")
    await brain.handle(session, "chiudi la tapparella della cucina")
    await brain.handle(session, "sì")
    assert catalog.entities["cover.tapparella_cucina"].state == "closed"

    turn = await brain.handle(session, "annulla")

    assert turn.kind == "annulla"
    assert turn.speech == (
        "Per annullare l'ultimo comando: porto Tapparella cucina all'80%. Confermi?"
    )
    assert turn.outcome == "conferma"
    assert agent.heard == ["chiudi la tapparella della cucina"]  # niente LLM per annullare

    turn = await brain.handle(session, "sì")

    assert turn.executed
    assert turn.speech == "Fatto: ho portato Tapparella cucina all'80%."
    kitchen = catalog.entities["cover.tapparella_cucina"]
    assert (kitchen.state, kitchen.attributes["current_position"]) == ("open", 80)
    # Un annulla non si annulla.
    turn = await brain.handle(session, "annulla")
    assert turn.speech == "Non ho niente da annullare."


async def test_undo_always_asks_even_when_policy_would_not(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adulto")
    turn = await brain.handle(session, "accendi la luce della cucina")
    assert turn.executed  # verde, senza conferma

    turn = await brain.handle(session, "annulla")

    assert turn.decision is not None
    assert turn.decision.outcome is Outcome.EXECUTE  # nel registro resta quella vera
    assert turn.outcome == "conferma"
    assert turn.awaiting_reply
    assert catalog.entities["light.cucina"].state == "on"


async def test_undo_of_a_lock_needs_the_second_factor(casa: dict[str, Any], clock: Clock) -> None:
    catalog = build_catalog(raw_from(casa, exposure="all"))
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
    session = Session(role="adulto")
    await brain.handle(session, "chiudi a chiave la porta")
    await brain.handle(session, "sì")
    assert catalog.entities["lock.porta_ingresso"].state == "locked"

    turn = await brain.handle(session, "annulla")
    assert turn.outcome == "conferma_secondo_fattore"
    assert "servirà anche il secondo fattore" in turn.speech

    turn = await brain.handle(session, "sì")
    assert approvals == ["Sblocco Porta ingresso"]
    assert not turn.executed
    assert catalog.entities["lock.porta_ingresso"].state == "locked"


async def test_undo_is_denied_by_role(casa: dict[str, Any], clock: Clock) -> None:
    catalog = build_catalog(raw_from(casa, exposure="all"))
    door = catalog.entities["lock.porta_ingresso"]
    catalog.update_state(door.entity_id, {"state": "unlocked", "attributes": door.attributes})
    lock = Plan((Action("lock", "lock", ("lock.porta_ingresso",)),))
    brain, _ = make_brain(catalog, simulated(catalog), clock, AgentReply(plan=lock))
    session = Session(role="adulto")
    await brain.handle(session, "chiudi a chiave la porta")
    await brain.handle(session, "sì")

    session.role = "ragazzo"
    turn = await brain.handle(session, "annulla")

    assert turn.outcome == "nega"
    assert turn.speech.startswith("Non posso farlo:")


async def test_nothing_to_undo(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(catalog, simulated(catalog), clock)
    turn = await brain.handle(Session(role="adulto"), "annulla")
    assert turn.speech == "Non ho niente da annullare."
    assert turn.outcome == "risposta"
    assert agent.heard == []


async def test_undo_expires(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adulto")
    await brain.handle(session, "accendi la luce della cucina")
    clock.now += 601

    turn = await brain.handle(session, "annulla")

    assert turn.speech.startswith("È passato troppo tempo")
    assert session.last_execution is None


async def test_already_as_before(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adulto")
    await brain.handle(session, "accendi la luce della cucina")
    light = catalog.entities["light.cucina"]
    catalog.update_state(light.entity_id, {"state": "off", "attributes": light.attributes})

    turn = await brain.handle(session, "annulla")

    assert turn.speech == "È già tutto com'era prima."


async def test_annulla_while_confirming_only_cancels(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog,
        simulated(catalog),
        clock,
        AgentReply(plan=LIGHT_ON),
        AgentReply(plan=CLOSE_KITCHEN),
        policy=RELAXED,
    )
    session = Session(role="adulto")
    await brain.handle(session, "accendi la luce della cucina")  # eseguito
    await brain.handle(session, "chiudi la tapparella della cucina")  # chiede conferma

    turn = await brain.handle(session, "annulla")

    assert turn.speech == "Va bene, non faccio niente."
    assert catalog.entities["light.cucina"].state == "on"  # il comando prima resta


async def test_the_agent_hears_about_the_undo(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, simulated(catalog), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adulto")
    await brain.handle(session, "accendi la luce della cucina")
    await brain.handle(session, "annulla")
    await brain.handle(session, "sì")

    notes = session.conversation.take_notes()

    assert notes == [
        {
            "type": "text",
            "text": "(Nel frattempo: l'utente ha chiesto di annullare l'ultimo comando. "
            "Eseguito in modalità prova (nessuna azione reale).)",
        }
    ]
    # L'esito del piano dell'agente resta il suo.
    [result] = session.conversation.take_pending_results()
    assert result["content"] == "Eseguito in modalità prova (nessuna azione reale)."


class TroubledExecutor:
    """Esegue per davvero (finto), ma la tapparella non risponde."""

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
    session = Session(role="adulto")
    await brain.handle(session, "luce accesa e tapparella giù")

    turn = await brain.handle(session, "sì")

    assert turn.speech == (
        "C'è un problema: Tapparella cucina non ha risposto. Il resto l'ho fatto: Luce cucina."
    )
    [result] = session.conversation.take_pending_results()
    assert result["content"] == "Eseguito in parte: Tapparella cucina non ha risposto."


class FailingExecutor:
    """HA rifiuta il comando: non è cambiato niente."""

    dry_run = False

    async def execute(self, plan: Plan) -> ExecutionReport:
        return ExecutionReport(
            (EntityResult("light.cucina", "Luce cucina", Status.FAILED, "off", "off"),),
            dry_run=False,
            error="home_assistant_error: irraggiungibile",
            sent=1,
        )


async def test_a_total_failure_is_not_an_execution(catalog: Catalog, clock: Clock) -> None:
    brain, _ = make_brain(
        catalog, FailingExecutor(), clock, AgentReply(plan=LIGHT_ON), policy=RELAXED
    )
    session = Session(role="adulto")

    turn = await brain.handle(session, "accendi la luce della cucina")

    assert turn.outcome == "fallito"
    assert turn.speech == "C'è un problema: non sono riuscito a comandare Luce cucina."
    [result] = session.conversation.take_pending_results()
    assert result["content"] == "Non eseguito: non sono riuscito a comandare Luce cucina."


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
    session = Session(role="adulto")
    await brain.handle(session, "chiudi il garage")

    turn = await brain.handle(session, "sì")

    assert turn.speech == (
        "Fatto: ho chiuso Basculante garage. "
        "Basculante garage non ha ancora finito: controlla che arrivi in fondo."
    )


class StopsAfterFirst:
    """Esegue la prima azione (sulla casa simulata) e poi HA rifiuta la seconda."""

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
    session = Session(role="adulto")
    await brain.handle(session, "luce, tapparella e caldaia")
    await brain.handle(session, "sì")
    # Intanto qualcuno spegne la caldaia a mano: Bartimaeus non c'entra.
    boiler = catalog.entities["switch.presa_caldaia"]
    catalog.update_state(boiler.entity_id, {"state": "off", "attributes": boiler.attributes})

    turn = await brain.handle(session, "annulla")

    assert turn.plan is not None
    assert turn.plan.entity_ids == ("light.cucina",)
