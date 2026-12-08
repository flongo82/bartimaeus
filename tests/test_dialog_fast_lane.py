"""La corsia veloce vista dal dialogo: niente agente, ma stessa policy, conferme e annulla."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bartimaeus.agent import AgentReply
from bartimaeus.audit import AuditLog
from bartimaeus.dialog import Session
from bartimaeus.execution import SimulatedExecutor
from bartimaeus.fast_lane import FastLane
from bartimaeus.ha.catalog import Catalog
from bartimaeus.policy import Outcome, load_policy
from tests.test_dialog import CLOSE_KITCHEN, Clock, make_brain, outcome
from tests.test_fast_lane import StubClient, recognized

RELAXED = replace(load_policy(), always_confirm=False)

# "accendi la luce della cucina"
KITCHEN_LIGHT_ON = recognized("HassTurnOn", ["light.cucina"], area="Cucina", domain="light")
# "chiudi la tapparella della cucina"
CLOSE_KITCHEN_SHUTTER = recognized(
    "HassTurnOff", ["cover.tapparella_cucina"], device_class="shutter", area="Cucina"
)


@pytest.fixture
def clock() -> Clock:
    return Clock()


def lane(*results: dict[str, Any] | None) -> FastLane:
    """Una corsia veloce il cui Home Assistant riconosce sempre `results`."""
    return FastLane(StubClient({"results": list(results)}))


def notes(session: Session) -> list[str]:
    return [n["text"] for n in session.conversation.take_notes()]


async def test_simple_command_skips_the_agent(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        policy=RELAXED,
        fast_lane=lane(KITCHEN_LIGHT_ON),
    )
    session = Session(role="adulto")

    turn = await brain.handle(session, "accendi la luce della cucina")

    assert agent.heard == []
    assert turn.executed
    assert turn.speech == "Fatto: ho acceso Luce cucina."
    assert turn.agent is None
    assert turn.fast_lane is not None and turn.fast_lane.intent == "HassTurnOn"
    assert turn.plan is not None and turn.plan.source == "corsia_veloce"
    assert catalog.entities["light.cucina"].state == "on"
    # L'agente lo saprà alla frase dopo.
    assert notes(session) == [
        "(Nel frattempo: l'utente ha detto «accendi la luce della cucina» e l'ho capito "
        "senza di te: accendo Luce cucina. Eseguito in modalità prova (nessuna azione reale).)"
    ]


async def test_fast_lane_plans_are_confirmed_like_the_agents(
    catalog: Catalog, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        fast_lane=lane(CLOSE_KITCHEN_SHUTTER),
    )
    session = Session(role="adulto")

    turn = await brain.handle(session, "chiudi la tapparella della cucina")

    assert turn.awaiting_reply
    assert turn.speech == "Chiudo Tapparella cucina. Confermi?"
    assert not turn.executed

    turn = await brain.handle(session, "sì")

    assert turn.executed
    assert turn.speech == "Fatto: ho chiuso Tapparella cucina."
    assert agent.heard == []
    assert notes(session) == [
        "(Nel frattempo: l'utente ha detto «chiudi la tapparella della cucina» e l'ho capito "
        "senza di te: chiudo Tapparella cucina. Eseguito in modalità prova (nessuna azione reale).)"
    ]


async def test_refusing_a_fast_lane_plan_is_told_to_the_agent(
    catalog: Catalog, clock: Clock
) -> None:
    brain, _ = make_brain(
        catalog, SimulatedExecutor(lambda: catalog), clock, fast_lane=lane(CLOSE_KITCHEN_SHUTTER)
    )
    session = Session(role="adulto")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "no")

    assert turn.speech == "Va bene, non faccio niente."
    assert catalog.entities["cover.tapparella_cucina"].state == "open"
    assert notes(session) == [
        "(Nel frattempo: l'utente ha detto «chiudi la tapparella della cucina» e l'ho capito "
        "senza di te: chiudo Tapparella cucina. Annullato dall'utente.)"
    ]


async def test_policy_still_denies(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(
        catalog, SimulatedExecutor(lambda: catalog), clock, fast_lane=lane(CLOSE_KITCHEN_SHUTTER)
    )
    session = Session(role="ospite")  # solo azioni verdi; le tapparelle sono gialle

    turn = await brain.handle(session, "chiudi la tapparella della cucina")

    assert turn.decision is not None and turn.decision.outcome is Outcome.DENY
    assert turn.speech.startswith("Non posso farlo: il ruolo 'ospite' arriva al massimo")
    assert agent.heard == []
    assert catalog.entities["cover.tapparella_cucina"].state == "open"
    [note] = notes(session)
    assert "Negato dalla policy di sicurezza" in note


async def test_a_risky_scene_still_needs_the_second_factor(catalog: Catalog, clock: Clock) -> None:
    # "esco di casa": la scena comanda anche la serratura, che Bartimaeus non vede.
    scene = recognized("HassTurnOn", ["scene.esco_di_casa"], name="Esco di casa")
    brain, _ = make_brain(
        catalog, SimulatedExecutor(lambda: catalog), clock, policy=RELAXED, fast_lane=lane(scene)
    )

    turn = await brain.handle(Session(role="adulto"), "esco di casa")

    assert turn.decision is not None
    assert turn.decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert not turn.executed


async def test_unrecognized_sentences_go_to_the_agent(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        AgentReply(text="Ci sono 20 gradi e mezzo."),
        fast_lane=lane(None),
    )

    turn = await brain.handle(Session(role="adulto"), "che temperatura c'è in soggiorno")

    assert agent.heard == ["che temperatura c'è in soggiorno"]
    assert turn.speech == "Ci sono 20 gradi e mezzo."
    assert turn.fast_lane is not None
    assert turn.fast_lane.reason == "Home Assistant non l'ha riconosciuta"


async def test_a_new_command_instead_of_yes_cancels_the_agents_plan(
    catalog: Catalog, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        AgentReply(plan=CLOSE_KITCHEN),
        policy=RELAXED,
        # La prima frase HA non la riconosce, la seconda sì.
        fast_lane=FastLane(_Sequence([None], [KITCHEN_LIGHT_ON])),
    )
    session = Session(role="adulto")
    turn = await brain.handle(session, "abbassa un po' la tapparella")
    assert turn.awaiting_reply

    turn = await brain.handle(session, "accendi la luce della cucina")

    assert turn.executed
    assert agent.heard == ["abbassa un po' la tapparella"]
    assert catalog.entities["cover.tapparella_cucina"].state == "open"
    assert outcome(session) == (
        "Annullato: invece di confermare, l'utente ha detto altro (vedi messaggio)."
    )
    [note] = notes(session)
    assert "«accendi la luce della cucina»" in note


async def test_undo_works_after_a_fast_lane_command(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        policy=RELAXED,
        fast_lane=lane(KITCHEN_LIGHT_ON),
    )
    session = Session(role="adulto")
    await brain.handle(session, "accendi la luce della cucina")

    turn = await brain.handle(session, "annulla")
    assert turn.speech == "Per annullare l'ultimo comando: spengo Luce cucina. Confermi?"
    turn = await brain.handle(session, "sì")

    assert turn.executed
    assert catalog.entities["light.cucina"].state == "off"
    assert agent.heard == []


async def test_audit_records_the_fast_lane(catalog: Catalog, clock: Clock, tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "registro.jsonl")
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        AgentReply(text="Non so."),
        policy=RELAXED,
        audit=audit,
        fast_lane=FastLane(_Sequence([KITCHEN_LIGHT_ON], [None])),
    )
    agent.model = "modello-finto"  # type: ignore[attr-defined]
    session = Session(role="adulto")
    await brain.handle(session, "accendi la luce della cucina")
    await brain.handle(session, "che ore sono")

    used, skipped = audit.read()
    assert used["piano"]["fonte"] == "corsia_veloce"
    assert used["corsia_veloce"]["usata"] is True
    assert used["corsia_veloce"]["intento"] == "HassTurnOn"
    assert used["corsia_veloce"]["motivo"] is None
    assert "agente" not in used
    assert skipped["corsia_veloce"] == {
        "usata": False,
        "intento": None,
        "motivo": "Home Assistant non l'ha riconosciuta",
        "secondi": skipped["corsia_veloce"]["secondi"],
    }
    assert "agente" in skipped


class _Sequence(StubClient):
    """Un Home Assistant che riconosce le frasi in sequenza: una lista di risultati per frase."""

    def __init__(self, *answers: list[dict[str, Any] | None]) -> None:
        super().__init__()
        self.answers = list(answers)

    async def command(self, command_type: str, **payload: Any) -> Any:
        self.sent.append((command_type, payload))
        return {"results": self.answers.pop(0)}
