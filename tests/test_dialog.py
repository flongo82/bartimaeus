"""The dialog: plans, policy, confirmations and expiry, in Italian and in English."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from bartimaeus.agent import AgentReply, Conversation
from bartimaeus.dialog import (
    DRY_RUN_OUTCOME,
    Brain,
    Session,
    hint_items,
    is_contradiction,
    is_doubt,
    is_hint_echo,
    parse_yes_no,
    strip_name,
)
from bartimaeus.execution import DryRunExecutor, EntityResult, ExecutionReport, Status
from bartimaeus.ha.catalog import Catalog, build_catalog
from bartimaeus.languages import Language, get_language
from bartimaeus.memory import HouseMemory
from bartimaeus.plan import Action, Plan
from bartimaeus.policy import Outcome, PolicyConfig, load_policy
from tests.conftest import raw_from

IT = get_language("it")
EN = get_language("en")

LIGHT_ON = Plan((Action("light", "turn_on", ("light.cucina",)),))
CLOSE_KITCHEN = Plan((Action("cover", "close_cover", ("cover.tapparella_cucina",)),))
OPEN_GARAGE = Plan((Action("cover", "open_cover", ("cover.basculante_garage",)),))
# What the speech service was told to expect: the name, the answers, some names of the house.
HINTS = (
    "Bartimeus. Sì, no, annulla, lascia stare. Luce cucina, Plafoniera soggiorno, "
    "Tapparella cucina. Cucina, Soggiorno, Camera matrimoniale, Cameretta, Garage."
)
HEAT_TO_30 = Plan(
    (Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 30}),)
)


class StubAgent:
    """Returns prepared replies, as the real agent would."""

    def __init__(self, *replies: AgentReply) -> None:
        self.replies = list(replies)
        self.heard: list[str] = []

    async def respond(
        self,
        conversation: Conversation,
        text: str,
        catalog: Catalog,
        *,
        area: str | None = None,
        now: datetime | None = None,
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
    """The outcome the model would be told on the next turn."""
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
    language: Language = IT,
    **kwargs: Any,
) -> tuple[Brain, StubAgent]:
    agent = StubAgent(*replies)
    brain = Brain(
        agent,  # type: ignore[arg-type]
        lambda: catalog,
        policy or load_policy(),
        executor,
        language=language,
        clock=clock,
        **kwargs,
    )
    return brain, agent


async def test_text_replies_pass_through(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(text="Ci sono 20 gradi."))
    turn = await brain.handle(Session(role="adult"), "che temperatura c'è?")
    assert turn.speech == "Ci sono 20 gradi."
    assert not turn.awaiting_reply
    assert turn.outcome == "reply"


@pytest.mark.parametrize(
    "question",
    [
        "In quale stanza?",
        # The question first, then what can be chosen.
        "Quale luce vuoi accendere? Ho la luce della cucina e la lampada del comodino.",
    ],
)
async def test_a_question_from_the_agent_waits_for_the_answer(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, question: str
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(text=question))
    turn = await brain.handle(Session(role="adult"), "accendi la luce")
    assert turn.speech == question
    assert turn.awaiting_reply
    assert turn.outcome == "reply"


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("Bartimeus, accendi la luce.", "accendi la luce."),
        ("Bartimaus", ""),  # how Canary wrote it
        ("bartimeo annulla", "annulla"),
        ("Barti meus chiudi", "chiudi"),
        ("ok, Bartimeus, spegni", "spegni"),  # what the wake word let through first
        ("accendi la luce", "accendi la luce"),
        ("Bartolomeo dorme", "Bartolomeo dorme"),
        ("accendi la luce, Bartimeus", "accendi la luce, Bartimeus"),  # only at the start
        ("luce Bartimeus", "luce Bartimeus"),  # a real word first, not a leftover
        ("o s' Bartimeus apri", "apri"),
    ],
)
def test_strip_name(text: str, left: str) -> None:
    assert strip_name(text) == left


async def test_the_name_is_left_out(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(text="Ci sono 20 gradi."))
    await brain.handle(Session(role="adult"), "Bartimeus, che temperatura c'è?")
    assert agent.heard == ["che temperatura c'è?"]


async def test_the_name_alone_waits_for_the_request(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(catalog, executor, clock)
    turn = await brain.handle(Session(role="adult"), "Bartimaus.")
    assert turn.speech == "Dimmi."
    assert turn.awaiting_reply
    assert turn.outcome == "reply"
    assert agent.heard == []


async def test_the_name_alone_keeps_a_confirmation_waiting(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella in cucina")

    turn = await brain.handle(session, "Bartimeus")
    assert turn.speech == "Dimmi."
    turn = await brain.handle(session, "sì")

    assert turn.executed
    assert executor.executed == [CLOSE_KITCHEN]


@pytest.mark.parametrize(
    ("language", "text", "reply"),
    [
        (IT, "Grazie.", "Prego."),
        (IT, "Bartimeus, va bene", "Ok."),
        (EN, "Thank you!", "You're welcome."),
        (EN, "ok", "Okay."),
    ],
)
async def test_thanks_and_ok_need_no_agent(
    catalog: Catalog,
    executor: DryRunExecutor,
    clock: Clock,
    language: Language,
    text: str,
    reply: str,
) -> None:
    brain, agent = make_brain(catalog, executor, clock, language=language)
    turn = await brain.handle(Session(role="adult"), text)
    assert turn.speech == reply
    assert not turn.awaiting_reply
    assert turn.outcome == "reply"
    assert agent.heard == []


async def test_ok_after_a_question_is_an_answer(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(text="Chiudo quella della cucina?"),
        AgentReply(plan=CLOSE_KITCHEN),
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella")

    turn = await brain.handle(session, "ok")

    assert agent.heard == ["chiudi la tapparella", "ok"]
    assert turn.plan == CLOSE_KITCHEN
    # Only the next sentence answers the question: later, "ok" is just "ok".
    await brain.handle(session, "no")
    assert (await brain.handle(session, "ok")).speech == "Ok."


async def test_green_plan_runs_when_confirmation_is_not_required(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    relaxed = replace(load_policy(), always_confirm=False)
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=LIGHT_ON), policy=relaxed)
    session = Session(role="adult")

    turn = await brain.handle(session, "accendi la luce in cucina")

    assert turn.speech == "Fatto: ho acceso Luce cucina."
    assert turn.executed
    assert turn.outcome == "executed"
    assert executor.executed == [LIGHT_ON]
    assert outcome(session) == DRY_RUN_OUTCOME


async def test_confirm_then_yes(catalog: Catalog, executor: DryRunExecutor, clock: Clock) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")

    turn = await brain.handle(session, "chiudi la tapparella della cucina")
    assert turn.speech == "Chiudo Tapparella cucina. Confermi?"
    assert turn.awaiting_reply
    assert turn.decision is not None and turn.decision.outcome is Outcome.CONFIRM
    assert (turn.kind, turn.outcome) == ("command", "confirm")
    assert executor.executed == []

    turn = await brain.handle(session, "sì, grazie")
    assert turn.speech == "Fatto: ho chiuso Tapparella cucina."
    assert turn.executed
    assert (turn.kind, turn.outcome) == ("confirmation", "executed")
    assert executor.executed == [CLOSE_KITCHEN]
    # The "yes" is handled without bothering the agent.
    assert agent.heard == ["chiudi la tapparella della cucina"]


async def test_a_guess_is_said_before_the_plan(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    guess = replace(
        LIGHT_ON,
        assumptions=("non hai detto quale luce: ho scelto l'unica spenta", "  Va bene?  "),
    )
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=guess))
    session = Session(role="adult")

    turn = await brain.handle(session, "accendi la luce")

    assert turn.speech == (
        "Non hai detto quale luce: ho scelto l'unica spenta. Va bene? "
        "Accendo Luce cucina. Confermi?"
    )
    assert turn.awaiting_reply

    # Asked again, the plan alone: the guess has already been heard.
    turn = await brain.handle(session, "Grazie.")
    assert turn.speech == "Non ho capito. Accendo Luce cucina. Confermi? Rispondi sì o no."


async def test_confirm_then_no(catalog: Catalog, executor: DryRunExecutor, clock: Clock) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "no, lascia stare")

    assert turn.speech == "Va bene, non faccio niente."
    assert not turn.executed
    assert turn.outcome == "cancelled"
    assert executor.executed == []
    assert outcome(session) == "Cancelled by the user."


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
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "sì ma solo a metà")

    assert turn.speech == "Va bene, solo a metà allora?"
    assert executor.executed == []
    assert agent.heard[-1] == "sì ma solo a metà"
    assert session.pending is None


@pytest.mark.parametrize("doubt", ["Sicuro?", "Sei sicuro?", "sicuro", "Come?", "puoi ripetere?"])
async def test_a_doubt_runs_nothing_and_asks_again(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, doubt: str
) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, doubt)

    assert executor.executed == []
    assert turn.speech == (
        "Non ho ancora fatto niente. Chiudo Tapparella cucina. Confermi? Rispondi sì o no."
    )
    assert turn.awaiting_reply
    assert (turn.kind, turn.outcome) == ("confirmation", "confirm")
    assert agent.heard == ["chiudi la tapparella della cucina"]

    # The plan is still on hold: an unequivocal yes runs it.
    turn = await brain.handle(session, "sì, confermo")
    assert turn.executed
    assert executor.executed == [CLOSE_KITCHEN]


@pytest.mark.parametrize("heard", ["a zero", "Grazie.", "sono"])
async def test_a_word_or_two_neither_yes_nor_no_asks_again(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, heard: str
) -> None:
    # As speech recognition got "annulla" or a murmur in the voice tests.
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, heard)

    assert executor.executed == []
    assert turn.speech == "Non ho capito. Chiudo Tapparella cucina. Confermi? Rispondi sì o no."
    assert turn.awaiting_reply
    assert (turn.kind, turn.outcome) == ("confirmation", "confirm")
    assert agent.heard == ["chiudi la tapparella della cucina"]

    # The plan is still on hold: "annulla" cancels it, it does not undo an older command.
    turn = await brain.handle(session, "annulla")
    assert (turn.kind, turn.outcome) == ("confirmation", "cancelled")
    assert executor.executed == []


async def test_an_answer_with_both_yes_and_no_asks_again(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    # As speech recognition wrote on a cough in the voice tests: the first
    # words of the list of words it was told to expect.
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "Sì, no, annulla, lascia.")

    assert executor.executed == []
    assert turn.speech == "Non ho capito. Chiudo Tapparella cucina. Confermi? Rispondi sì o no."
    assert turn.awaiting_reply
    assert (turn.kind, turn.outcome) == ("confirmation", "confirm")
    assert agent.heard == ["chiudi la tapparella della cucina"]

    # The plan is still on hold: an unequivocal yes runs it.
    turn = await brain.handle(session, "sì")
    assert turn.executed
    assert executor.executed == [CLOSE_KITCHEN]


async def test_an_echo_of_the_speech_hints_asks_again(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    # As speech recognition wrote on a noise in the voice tests: a piece of its hints.
    brain, agent = make_brain(
        catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), speech_hints=HINTS
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "Cucina, Soggiorno, Garage.")

    assert executor.executed == []
    assert turn.speech == "Non ho capito. Chiudo Tapparella cucina. Confermi? Rispondi sì o no."
    assert turn.awaiting_reply
    assert agent.heard == ["chiudi la tapparella della cucina"]

    # A second one in a row gives up on the confirmation, still without the agent.
    turn = await brain.handle(session, "Cucina, Soggiorno, Garage.")
    assert turn.speech == "Non ho capito."
    assert not turn.awaiting_reply
    assert session.pending is None
    assert executor.executed == []
    assert agent.heard == ["chiudi la tapparella della cucina"]
    assert outcome(session) == "Cancelled: the answer to the confirmation was not understood."


async def test_a_clear_no_made_of_hints_is_still_a_no(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(
        catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), speech_hints=HINTS
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "No, annulla, lascia stare.")

    assert (turn.kind, turn.outcome) == ("confirmation", "cancelled")
    assert turn.speech == "Va bene, non faccio niente."


async def test_an_echo_of_the_speech_hints_is_not_a_request(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(catalog, executor, clock, speech_hints=HINTS)
    session = Session(role="adult")

    turn = await brain.handle(session, "Cucina, Soggiorno, Garage.")

    assert turn.speech == "Non ho capito."
    assert not turn.awaiting_reply
    assert (turn.kind, turn.outcome) == ("command", "reply")
    assert agent.heard == []


async def test_without_speech_hints_the_agent_hears_everything(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(text="Non ho capito."))

    await brain.handle(Session(role="adult"), "Cucina, Soggiorno, Garage.")

    assert agent.heard == ["Cucina, Soggiorno, Garage."]


async def test_the_answer_to_a_question_can_be_made_of_hints(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(text="In quali stanze?"),
        AgentReply(text="Va bene."),
        speech_hints=HINTS,
    )
    session = Session(role="adult")
    await brain.handle(session, "abbassa le tapparelle")

    await brain.handle(session, "Cucina, soggiorno.")

    assert agent.heard[-1] == "Cucina, soggiorno."


async def test_only_once_then_the_agent_answers(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(plan=CLOSE_KITCHEN),
        AgentReply(text="Non ho capito: vuoi che la chiuda?"),
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")
    await brain.handle(session, "a zero")

    turn = await brain.handle(session, "boh")

    assert turn.speech == "Non ho capito: vuoi che la chiuda?"
    assert agent.heard[-1] == "boh"
    assert session.pending is None
    assert executor.executed == []


async def test_a_longer_sentence_still_goes_to_the_agent(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(plan=CLOSE_KITCHEN),
        AgentReply(text="Quale?"),
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    await brain.handle(session, "no, quella del soggiorno")

    assert agent.heard[-1] == "no, quella del soggiorno"


async def test_english_asks_again_after_a_word_not_understood(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(
        catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), language=get_language("en")
    )
    session = Session(role="adult")
    await brain.handle(session, "close the kitchen shutter")

    turn = await brain.handle(session, "Thanks.")

    assert turn.speech.startswith("I didn't catch that. ")
    assert turn.speech.endswith("Please answer yes or no.")
    assert turn.awaiting_reply


async def test_the_question_says_why_a_value_is_unusual(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=HEAT_TO_30))
    session = Session(role="adult")

    turn = await brain.handle(session, "metti il termostato a 30 gradi")
    assert turn.speech == (
        "Imposto Termostato di casa a 30 gradi. "
        "Attenzione: 30 è fuori dall'intervallo abituale, da 16 a 26. Confermi?"
    )
    assert turn.awaiting_reply

    # Asked again after a doubt, it says it again.
    turn = await brain.handle(session, "Sicuro?")
    assert turn.speech == (
        "Non ho ancora fatto niente. Imposto Termostato di casa a 30 gradi. "
        "Attenzione: 30 è fuori dall'intervallo abituale, da 16 a 26. "
        "Confermi? Rispondi sì o no."
    )


async def test_a_doubt_after_expiry_runs_nothing(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    clock.now = 31
    turn = await brain.handle(session, "Sicuro?")

    assert turn.speech == "La richiesta è scaduta, quindi non ho fatto niente. Se vuoi, ripetila."
    assert executor.executed == []
    assert session.pending is None
    assert agent.heard == ["chiudi la tapparella della cucina"]


@pytest.mark.parametrize("answer", ["sì", "no"])
async def test_a_late_yes_or_no_is_not_sent_to_the_agent(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, answer: str
) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN))
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    clock.now = 31
    turn = await brain.handle(session, answer)

    assert turn.speech == "La richiesta è scaduta, quindi non ho fatto niente. Se vuoi, ripetila."
    assert executor.executed == []
    assert agent.heard == ["chiudi la tapparella della cucina"]
    assert outcome(session) == "Cancelled: the user did not confirm in time."


async def test_after_expiry_a_new_request_goes_to_the_agent(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), AgentReply(text="Ciao!")
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    clock.now = 31
    turn = await brain.handle(session, "ciao")

    assert turn.speech == "Ciao!"
    assert agent.heard[-1] == "ciao"


async def test_denied_by_role(catalog: Catalog, executor: DryRunExecutor, clock: Clock) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=OPEN_GARAGE))
    session = Session(role="teen")

    turn = await brain.handle(session, "apri il garage")

    assert turn.speech.startswith("Non posso farlo: il ruolo 'teen'")
    assert not turn.awaiting_reply
    assert turn.outcome == "denied"
    assert outcome(session).startswith("Denied by the safety policy")


async def test_a_red_guess_is_refused_with_a_reason(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    guess = replace(OPEN_GARAGE, assumptions=("non c'è un cancello: intendo il garage",))
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=guess))
    session = Session(role="adult")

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
    session = Session(role="adult")

    # Refused at once: asking for a yes that cannot be enough would be pointless.
    turn = await brain.handle(session, "apri il garage")

    assert turn.speech == (
        "È un'azione delicata e serve il secondo fattore, che non è ancora disponibile: "
        "non la faccio."
    )
    assert turn.outcome == "cancelled"
    assert not turn.awaiting_reply
    assert session.pending is None
    assert executor.executed == []
    # The agent knows that a confirmation cannot help.
    assert outcome(session) == (
        "Not executed: it needs the second factor, which is not available yet, "
        "so the user's confirmation cannot make it happen."
    )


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
    session = Session(role="adult")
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
        language=IT,
        clock=clock,
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    # Before the "yes" the blind disappears from the catalog (e.g. it is no longer exposed).
    entities = {k: v for k, v in catalog.entities.items() if k != "cover.tapparella_cucina"}
    current["catalog"] = replace(catalog, entities=entities)
    turn = await brain.handle(session, "sì")

    assert not turn.executed
    assert turn.speech == "Nel frattempo qualcosa è cambiato in casa, quindi non lo faccio."
    assert outcome(session).startswith("Not executed: the house changed in the meantime")


async def test_confirmation_applies_the_stricter_decision(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    current = {"catalog": catalog}
    brain = Brain(
        StubAgent(AgentReply(plan=CLOSE_KITCHEN)),  # type: ignore[arg-type]
        lambda: current["catalog"],
        load_policy(),
        executor,
        language=IT,
        clock=clock,
    )
    session = Session(role="adult")
    turn = await brain.handle(session, "chiudi la tapparella della cucina")
    assert turn.decision is not None and turn.decision.outcome is Outcome.CONFIRM

    # Before the "yes" someone changes the entity's type to "garage".
    shutter = catalog.entities["cover.tapparella_cucina"]
    entities = {**catalog.entities, shutter.entity_id: replace(shutter, device_class="garage")}
    current["catalog"] = replace(catalog, entities=entities)
    turn = await brain.handle(session, "sì")

    assert turn.decision is not None
    assert turn.decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert not turn.executed
    assert "secondo fattore" in turn.speech


async def test_quiet_hours_use_the_wall_clock(
    house: dict[str, Any], executor: DryRunExecutor, clock: Clock
) -> None:
    full = build_catalog(raw_from(house, exposure="all"))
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
        turn = await brain.handle(Session(role="adult"), "accendi la tv")
        assert turn.awaiting_reply is awaiting
        assert ("Siamo nelle ore di silenzio." in turn.speech) is awaiting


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
        # A question is never an answer: consent must be unequivocal.
        ("Sicuro?", None),
        ("sicuro", None),
        ("Sei sicuro?", None),
        ("sì?", None),
        ("no?", None),
        ("Sì, confermo.", True),
        # How speech recognition writes some of them.
        ("C", True),
        ("C.", True),
        ("C?", None),
        ("C no", None),
        ("A nulla.", False),
        ("nulla.", False),
        ("Da nulla.", False),
    ],
)
def test_parse_yes_no(text: str, expected: bool | None) -> None:
    assert parse_yes_no(text, IT) is expected


# --- In English ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("yes", True),
        ("Yes, please.", True),
        ("yeah sure", True),
        ("go ahead", True),
        ("OK, do it", True),
        ("all right, thanks Bartimaeus", True),
        ("no", False),
        ("No thanks.", False),
        ("never mind", False),
        ("don't do it", False),
        ("cancel", False),
        ("yes but only in the kitchen", None),
        ("no, just the kitchen", None),
        ("yes no", None),
        ("turn on the light", None),
        ("", None),
        ("sure", True),
        ("Sure?", None),
        ("Are you sure?", None),
        ("yes?", None),
    ],
)
def test_parse_yes_no_in_english(text: str, expected: bool | None) -> None:
    assert parse_yes_no(text, EN) is expected


@pytest.mark.parametrize(
    ("text", "language"), [("yes", IT), ("sure", IT), ("sì", EN), ("certo", EN), ("C", EN)]
)
def test_a_yes_in_another_language_is_not_an_answer(text: str, language: Language) -> None:
    assert parse_yes_no(text, language) is None


@pytest.mark.parametrize(
    ("text", "language", "expected"),
    [
        ("Sì, no, annulla, lascia.", IT, True),
        ("sì no", IT, True),
        ("No, va bene.", IT, True),
        ("sì, non farlo", IT, True),
        ("sì", IT, False),
        ("no, annulla, lascia stare", IT, False),
        ("sì, ma solo in cucina", IT, False),
        ("no, quella del soggiorno", IT, False),
        ("Cucina, Soggiorno, Garage.", IT, False),
        ("", IT, False),
        ("Yes, no, cancel, never.", EN, True),
        ("yes please", EN, False),
        ("no, just the kitchen", EN, False),
    ],
)
def test_is_contradiction(text: str, language: Language, expected: bool) -> None:
    assert is_contradiction(text, language) is expected


def test_hint_items() -> None:
    assert hint_items("Sì, no. Lascia stare;  Luce cucina\nGarage!") == (
        ("si",),
        ("no",),
        ("lascia", "stare"),
        ("luce", "cucina"),
        ("garage",),
    )
    assert hint_items(None) == ()
    assert hint_items(" , . ") == ()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Sì, no, annulla, lascia.", True),
        ("Cucina, Soggiorno, Garage.", True),
        ("Cucina, Soggiorno,", True),
        ("cucina soggiorno", True),
        ("Luce cucina, Tapparella.", True),
        # One hint alone is said for real.
        ("Sì.", False),
        ("Cucina.", False),
        ("Lascia stare.", False),
        ("Luce", False),
        # Shuffled, or with anything else in it, it is a sentence.
        ("Soggiorno, cucina.", False),
        ("Cucina, cucina.", False),
        ("accendi la luce cucina", False),
        ("Luce cucina, accendila", False),
        ("Cucina e soggiorno", False),
        ("", False),
    ],
)
def test_is_hint_echo(text: str, expected: bool) -> None:
    assert is_hint_echo(text, hint_items(HINTS)) is expected


def test_without_hints_nothing_is_an_echo() -> None:
    assert not is_hint_echo("Sì, no, annulla.", hint_items(None))


async def test_english_confirm_then_yes(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), language=EN)
    session = Session(role="adult")

    turn = await brain.handle(session, "close the kitchen blind")
    assert turn.speech == "I'll close Tapparella cucina. Shall I go ahead?"
    assert turn.awaiting_reply
    assert turn.outcome == "confirm"

    turn = await brain.handle(session, "yes, please")
    assert turn.speech == "Done: I closed Tapparella cucina."
    assert turn.executed
    assert executor.executed == [CLOSE_KITCHEN]
    assert agent.heard == ["close the kitchen blind"]
    assert outcome(session) == DRY_RUN_OUTCOME


async def test_english_confirm_then_no(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), language=EN)
    session = Session(role="adult")
    await brain.handle(session, "close the kitchen blind")

    turn = await brain.handle(session, "no, never mind")

    assert turn.speech == "All right, I won't do anything."
    assert turn.outcome == "cancelled"
    assert executor.executed == []
    assert outcome(session) == "Cancelled by the user."


async def test_english_denial_and_second_factor(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(plan=OPEN_GARAGE),
        AgentReply(plan=OPEN_GARAGE),
        language=EN,
    )

    turn = await brain.handle(Session(role="teen"), "open the garage")
    assert turn.speech == "I can't do that: the 'teen' role only goes up to yellow."

    # Without a second factor there is no point in asking for a yes.
    session = Session(role="adult")
    turn = await brain.handle(session, "open the garage")
    assert turn.speech == (
        "That's a sensitive action and needs the second factor, which isn't available yet, "
        "so I won't do it."
    )
    assert not turn.awaiting_reply
    assert session.pending is None
    assert executor.executed == []

    async def refuse(plan: Plan, description: str) -> bool:
        return False

    with_second_factor, _ = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(plan=OPEN_GARAGE),
        language=EN,
        second_factor=refuse,
    )
    turn = await with_second_factor.handle(Session(role="adult"), "open the garage")
    assert turn.speech == (
        "I'll open Basculante garage. It's a sensitive action: after your yes, "
        "the second factor will be needed too. Shall I go ahead?"
    )
    assert turn.awaiting_reply


async def test_english_unusual_value(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=HEAT_TO_30), language=EN)
    turn = await brain.handle(Session(role="adult"), "set the thermostat to 30")
    assert turn.speech.endswith("Note: 30 is outside the usual range, 16 to 26. Shall I go ahead?")


async def test_english_late_answer(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, agent = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), language=EN)
    session = Session(role="adult")
    await brain.handle(session, "close the kitchen blind")

    clock.now = 31
    turn = await brain.handle(session, "yes")

    assert turn.speech == (
        "The request has expired, so I didn't do anything. Say it again if you like."
    )
    assert executor.executed == []
    assert agent.heard == ["close the kitchen blind"]


@pytest.mark.parametrize(
    ("text", "language", "expected"),
    [
        ("Sicuro?", IT, True),
        ("sei sicuro, Bartimaeus?", IT, True),
        ("sicuro che è la cucina?", IT, False),
        ("Sure?", EN, True),
        ("Are you sure?", EN, True),
        ("sure you got the right one?", EN, False),
        ("", IT, False),
    ],
)
def test_is_doubt(text: str, language: Language, expected: bool) -> None:
    assert is_doubt(text, language) is expected


async def test_english_doubt_asks_again(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock
) -> None:
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=CLOSE_KITCHEN), language=EN)
    session = Session(role="adult")
    first = await brain.handle(session, "close the kitchen blind")

    turn = await brain.handle(session, "Sure?")

    assert executor.executed == []
    assert turn.speech == (
        "I haven't done anything yet. "
        + first.speech.removesuffix(" Shall I go ahead?")
        + " Shall I go ahead? Please answer yes or no."
    )
    assert turn.awaiting_reply


# --- What is said after running ----------------------------------------------------


class ReportingExecutor:
    """Returns a prepared report, as `HAExecutor` would after talking to HA."""

    dry_run = False

    def __init__(self, *results: tuple[str, str, Status]) -> None:
        self.report = ExecutionReport(
            tuple(EntityResult(e, name, status) for e, name, status in results), dry_run=False
        )

    async def execute(self, plan: Plan) -> ExecutionReport:
        return self.report


TWO_LIGHTS_OFF = Plan(
    (Action("light", "turn_off", ("light.plafoniera_soggiorno", "light.cucina")),)
)


async def speech_after(
    catalog: Catalog, clock: Clock, plan: Plan, *results: tuple[str, str, Status]
) -> tuple[str, str, str]:
    """Speech, outcome and what the agent is told, for a plan that ran with `results`."""
    relaxed = replace(load_policy(), always_confirm=False)
    brain = Brain(
        StubAgent(AgentReply(plan=plan)),  # type: ignore[arg-type]
        lambda: catalog,
        relaxed,
        ReportingExecutor(*results),  # type: ignore[arg-type]
        language=IT,
        clock=clock,
    )
    session = Session(role="adult")
    turn = await brain.handle(session, "fallo")
    return turn.speech, turn.outcome, outcome(session)


async def test_unverified_is_not_said_done(catalog: Catalog, clock: Clock) -> None:
    speech, result, told = await speech_after(
        catalog, clock, LIGHT_ON, ("light.cucina", "Luce cucina", Status.UNVERIFIED)
    )
    assert speech == (
        "Ho mandato il comando a Luce cucina, ma non ho potuto verificare che abbia funzionato."
    )
    assert result == "executed"
    assert told == "Executed. Sent, but the effect cannot be verified: Luce cucina."


async def test_already_as_requested_is_not_said_done(catalog: Catalog, clock: Clock) -> None:
    speech, _, told = await speech_after(
        catalog, clock, LIGHT_ON, ("light.cucina", "Luce cucina", Status.ALREADY)
    )
    assert speech == "Luce cucina era già come chiedevi."
    assert told == "Executed. Already as requested, so nothing changed: Luce cucina."


async def test_done_names_only_what_changed(catalog: Catalog, clock: Clock) -> None:
    speech, _, _ = await speech_after(
        catalog,
        clock,
        TWO_LIGHTS_OFF,
        ("light.plafoniera_soggiorno", "Plafoniera soggiorno", Status.DONE),
        ("light.cucina", "Luce cucina", Status.ALREADY),
    )
    assert speech == "Fatto: ho spento Plafoniera soggiorno. Luce cucina era già come chiedevi."


async def test_a_partial_plan_has_its_own_outcome(catalog: Catalog, clock: Clock) -> None:
    speech, result, told = await speech_after(
        catalog,
        clock,
        TWO_LIGHTS_OFF,
        ("light.plafoniera_soggiorno", "Plafoniera soggiorno", Status.DONE),
        ("light.cucina", "Luce cucina", Status.NO_RESPONSE),
    )
    assert speech == (
        "C'è un problema: Luce cucina non ha risposto. Il resto l'ho fatto: Plafoniera soggiorno."
    )
    assert result == "partial"
    assert told == "Partly executed: Luce cucina non ha risposto."


# --- Answers the house memory learned -------------------------------------------------


async def test_an_answer_not_understood_and_then_a_yes_is_learned(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, tmp_path: Path
) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    brain, _ = make_brain(
        catalog, executor, clock, *[AgentReply(plan=CLOSE_KITCHEN)] * 3, memory=memory
    )

    for _ in range(2):
        session = Session(role="adult")
        await brain.handle(session, "chiudi la tapparella")
        again = await brain.handle(session, "Gatto.")
        assert again.awaiting_reply
        assert (await brain.handle(session, "Sì.")).executed

    assert memory.trusted("answer") == {"gatto": "si"}
    # Now the word is understood at once.
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella")
    assert (await brain.handle(session, "Gatto.")).executed


async def always_yes(plan: Plan, description: str) -> bool:
    return True


async def test_a_learned_yes_is_never_a_second_factor(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, tmp_path: Path
) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    memory.confirm("answer", "gatto", "si", source="warm_up")
    brain, _ = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(plan=OPEN_GARAGE),
        memory=memory,
        second_factor=always_yes,
    )

    session = Session(role="adult")
    await brain.handle(session, "apri il garage")
    turn = await brain.handle(session, "Gatto.")

    assert not turn.executed


# --- Names the agent read as the house's ---------------------------------------------


async def test_the_agents_reading_of_a_name_is_learned_on_yes(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, tmp_path: Path
) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    plan = replace(
        CLOSE_KITCHEN,
        heard_as=(
            ("seranda", "tapparella"),  # heard, and a word of the house's names: learned
            ("Cucina", "Cucina"),  # nothing to learn
            ("garage", "tapparella"),  # not in the sentence: dropped
            ("seranda", "zanzariera"),  # not a name of this house: dropped
        ),
    )
    brain, _ = make_brain(catalog, executor, clock, AgentReply(plan=plan), memory=memory)

    session = Session(role="adult")
    await brain.handle(session, "chiudi la seranda della cucina")
    assert (await brain.handle(session, "sì")).executed

    assert [(e.heard, e.meant, e.confirmations) for e in memory.entries()] == [
        ("seranda", "tapparella", 1)
    ]


async def test_nothing_is_learned_from_a_plan_with_a_second_factor(
    catalog: Catalog, executor: DryRunExecutor, clock: Clock, tmp_path: Path
) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    plan = replace(OPEN_GARAGE, heard_as=(("basculande", "basculante"),))
    brain, _ = make_brain(
        catalog,
        executor,
        clock,
        AgentReply(plan=plan),
        memory=memory,
        second_factor=always_yes,
    )

    session = Session(role="adult")
    await brain.handle(session, "apri la basculande del garage")
    await brain.handle(session, "sì")

    assert len(memory) == 0
