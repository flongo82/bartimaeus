from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from bartimaeus.agent import AgentReply, Conversation
from bartimaeus.dialog import Brain, Session, parse_yes_no
from bartimaeus.execution import DryRunExecutor
from bartimaeus.ha.catalog import Catalog, build_catalog
from bartimaeus.plan import Action, Plan
from bartimaeus.policy import Outcome, PolicyConfig, load_policy
from tests.conftest import raw_from

LIGHT_ON = Plan((Action("light", "turn_on", ("light.cucina",)),))
CLOSE_KITCHEN = Plan((Action("cover", "close_cover", ("cover.tapparella_cucina",)),))
OPEN_GARAGE = Plan((Action("cover", "open_cover", ("cover.basculante_garage",)),))


class StubAgent:
    """Restituisce risposte preparate, come farebbe l'agente vero."""

    def __init__(self, *replies: AgentReply) -> None:
        self.replies = list(replies)
        self.heard: list[str] = []

    async def respond(
        self, conversation: Conversation, text: str, catalog: Catalog, *, area: str | None = None
    ) -> AgentReply:
        self.heard.append(text)
        conversation.take_pending_results()
        reply = self.replies.pop(0)
        if reply.plan is not None:
            conversation.await_outcome(["toolu_plan"], "toolu_plan")
        return reply


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def outcome(session: Session) -> str:
    """L'esito che verrebbe riferito al modello al turno successivo."""
    [result] = session.conversation.take_pending_results()
    return result["content"]


@pytest.fixture
def executor() -> DryRunExecutor:
    return DryRunExecutor()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def make_brain(
    catalog: Catalog,
    executor: DryRunExecutor,
    clock: Clock,
    *replies: AgentReply,
    policy: PolicyConfig | None = None,
    **kwargs: Any,
) -> tuple[Brain, StubAgent]:
    agent = StubAgent(*replies)
    brain = Brain(
        agent,  # type: ignore[arg-type]
        lambda: catalog,
        policy or load_policy(),
        executor,
        clock=clock,
        **kwargs,
    )
    return brain, agent


async def test_text_replies_pass_through(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(text="Ci sono 20 gradi."))
    turn = await brain.handle(Session(role="adulto"), "che temperatura c'è?")
    assert turn.speech == "Ci sono 20 gradi."
    assert not turn.awaiting_reply


async def test_green_plan_runs_when_confirmation_is_not_required(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    relaxed = replace(load_policy(), always_confirm=False)
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=LIGHT_ON), policy=relaxed)
    session = Session(role="adulto")

    turn = await brain.handle(session, "accendi la luce in cucina")

    assert turn.speech == "Fatto: ho acceso Luce cucina."
    assert turn.executed
    assert executor.executed == [LIGHT_ON]
    assert outcome(session) == "Eseguito in modalità prova (nessuna azione reale)."


async def test_confirm_then_yes(catalog: Catalog, executor: DryRunExecutor, clock: Clock) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adulto")

    turn = await brain.handle(session, "chiudi la tapparella della cucina")
    assert turn.speech == "Chiudo Tapparella cucina. Confermi?"
    assert turn.awaiting_reply
    assert turn.decision is not None and turn.decision.outcome is Outcome.CONFIRM
    assert executor.executed == []

    turn = await brain.handle(session, "sì, grazie")
    assert turn.speech == "Fatto: ho chiuso Tapparella cucina."
    assert turn.executed
    assert executor.executed == [CLOSE_KITCHEN]
    # Il "sì" è gestito senza disturbare l'agente.
    assert agent.heard == ["chiudi la tapparella della cucina"]


async def test_confirm_then_no(catalog: Catalog, executor: DryRunExecutor, clock: Clock) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adulto")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "no, lascia stare")

    assert turn.speech == "Va bene, non faccio niente."
    assert not turn.executed
    assert executor.executed == []
    assert outcome(session) == "Annullato dall'utente."


async def test_anything_else_cancels_and_becomes_a_new_request(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(plan=CLOSE_KITCHEN),
        AgentReply(text="Va bene, solo a metà allora?"),
    )
    session = Session(role="adulto")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "sì ma solo a metà")

    assert turn.speech == "Va bene, solo a metà allora?"
    assert executor.executed == []
    assert agent.heard[-1] == "sì ma solo a metà"
    assert session.pending is None


@pytest.mark.parametrize("answer", ["sì", "no"])
async def test_a_late_yes_or_no_is_not_sent_to_the_agent(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, answer: str
) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adulto")
    await brain.handle(session, "chiudi la tapparella della cucina")

    clock.now = 31
    turn = await brain.handle(session, answer)

    assert turn.speech == "La richiesta è scaduta, quindi non ho fatto niente. Se vuoi, ripetila."
    assert executor.executed == []
    assert agent.heard == ["chiudi la tapparella della cucina"]
    assert outcome(session) == "Annullato: l'utente non ha confermato in tempo."


async def test_after_expiry_a_new_request_goes_to_the_agent(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), AgentReply(text="Ciao!")
    )
    session = Session(role="adulto")
    await brain.handle(session, "chiudi la tapparella della cucina")

    clock.now = 31
    turn = await brain.handle(session, "ciao")

    assert turn.speech == "Ciao!"
    assert agent.heard[-1] == "ciao"


async def test_denied_by_role(catalog: Catalog, executor: DryRunExecutor, clock: Clock) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=OPEN_GARAGE))
    session = Session(role="ragazzo")

    turn = await brain.handle(session, "apri il garage")

    assert turn.speech.startswith("Non posso farlo: il ruolo 'ragazzo'")
    assert not turn.awaiting_reply
    assert outcome(session).startswith("Negato dalla policy di sicurezza")


async def test_a_red_guess_is_refused_with_a_reason(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    guess = replace(OPEN_GARAGE, assumptions=("non c'è un cancello: intendo il garage",))
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=guess))
    session = Session(role="adulto")

    turn = await brain.handle(session, "apri il cancello")

    assert turn.speech == (
        "Non posso farlo: su un'azione delicata (Basculante garage) non vado a intuito, "
        "chiedimelo in modo esplicito."
    )
    assert not turn.awaiting_reply
    assert not executor.executed


async def test_second_factor_missing(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=OPEN_GARAGE))
    session = Session(role="adulto")

    turn = await brain.handle(session, "apri il garage")
    assert "secondo fattore" in turn.speech
    turn = await brain.handle(session, "sì")

    assert not turn.executed
    assert "non è ancora disponibile" in turn.speech
    assert executor.executed == []


@pytest.mark.parametrize("approved", [True, False])
async def test_second_factor(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, approved: bool
) -> None:
    asked: list[str] = []

    async def second_factor(plan: Plan, description: str) -> bool:
        asked.append(description)
        return approved

    brain, _ = make_brain(
        catalog, executor, clock, AgentReply(plan=OPEN_GARAGE), second_factor=second_factor
    )
    session = Session(role="adulto")
    await brain.handle(session, "apri il garage")
    turn = await brain.handle(session, "confermo")

    assert asked == ["Apro Basculante garage"]
    assert turn.executed is approved
    assert executor.executed == ([OPEN_GARAGE] if approved else [])


async def test_confirmation_rechecks_a_changed_house(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    current = {"catalog": catalog}
    brain = Brain(
        StubAgent(AgentReply(plan=CLOSE_KITCHEN)),  # type: ignore[arg-type]
        lambda: current["catalog"],
        load_policy(),
        executor,
        clock=clock,
    )
    session = Session(role="adulto")
    await brain.handle(session, "chiudi la tapparella della cucina")

    # Prima del "sì" la tapparella sparisce dal catalogo (es. non è più esposta).
    entities = {k: v for k, v in catalog.entities.items() if k != "cover.tapparella_cucina"}
    current["catalog"] = replace(catalog, entities=entities)
    turn = await brain.handle(session, "sì")

    assert not turn.executed
    assert turn.speech == "Nel frattempo qualcosa è cambiato in casa, quindi non lo faccio."
    assert outcome(session).startswith("Non eseguito: nel frattempo la casa è cambiata")


async def test_confirmation_applies_the_stricter_decision(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    current = {"catalog": catalog}
    brain = Brain(
        StubAgent(AgentReply(plan=CLOSE_KITCHEN)),  # type: ignore[arg-type]
        lambda: current["catalog"],
        load_policy(),
        executor,
        clock=clock,
    )
    session = Session(role="adulto")
    turn = await brain.handle(session, "chiudi la tapparella della cucina")
    assert turn.decision is not None and turn.decision.outcome is Outcome.CONFIRM

    # Prima del "sì" qualcuno cambia il tipo dell'entità in "garage".
    shutter = catalog.entities["cover.tapparella_cucina"]
    entities = {**catalog.entities, shutter.entity_id: replace(shutter, device_class="garage")}
    current["catalog"] = replace(catalog, entities=entities)
    turn = await brain.handle(session, "sì")

    assert turn.decision is not None
    assert turn.decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert not turn.executed
    assert "secondo fattore" in turn.speech


async def test_quiet_hours_use_the_wall_clock(
    casa: dict[str, Any], executor: DryRunExecutor, clock: Clock
) -> None:
    full = build_catalog(raw_from(casa, exposure="all"))
    tv = Plan((Action("media_player", "turn_on", ("media_player.tv_soggiorno",)),))
    relaxed = replace(load_policy(), always_confirm=False)

    for hour, awaiting in ((12, False), (23, True)):
        brain, _ = make_brain(
            full,
            executor,
            clock,
            AgentReply(plan=tv),
            policy=relaxed,
            wall_clock=lambda hour=hour: datetime(2026, 11, 8, hour, 30),
        )
        turn = await brain.handle(Session(role="adulto"), "accendi la tv")
        assert turn.awaiting_reply is awaiting


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("sì", True),
        ("Si!", True),
        ("sì, grazie", True),
        ("va bene", True),
        ("ok procedi", True),
        ("confermo Bartimeus", True),
        ("no", False),
        ("No, grazie.", False),
        ("lascia stare", False),
        ("annulla", False),
        ("sì ma solo in cucina", None),
        ("no, solo in cucina", None),
        ("sì no", None),
        ("accendi la luce", None),
        ("", None),
        ("va benedetto", None),
    ],
)
def test_parse_yes_no(text: str, expected: bool | None) -> None:
    assert parse_yes_no(text) is expected
