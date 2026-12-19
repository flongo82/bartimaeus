"""The fast lane as the dialog sees it: no agent, but the same policy, confirmations and undo."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bartimaeus.agent import AgentReply
from bartimaeus.audit import AuditLog
from bartimaeus.dialog import DRY_RUN_OUTCOME, Session
from bartimaeus.execution import SimulatedExecutor
from bartimaeus.fast_lane import FastLane
from bartimaeus.ha.catalog import Catalog
from bartimaeus.languages import Language, get_language
from bartimaeus.memory import HouseMemory
from bartimaeus.policy import Outcome, load_policy
from tests.test_dialog import CLOSE_KITCHEN, Clock, make_brain, outcome
from tests.test_fast_lane import (
    BEDSIDE_LAMP_ON,
    BEDSIDE_NOT_FOUND,
    MISHEARD,
    UPSTAIRS_BLINDS,
    BySentence,
    StubClient,
    recognized,
)

IT = get_language("it")
EN = get_language("en")

RELAXED = replace(load_policy(), always_confirm=False)

# "accendi la luce della cucina" (turn on the kitchen light)
KITCHEN_LIGHT_ON = recognized("HassTurnOn", ["light.cucina"], area="Cucina", domain="light")
# "chiudi la tapparella della cucina" (close the kitchen blind)
CLOSE_KITCHEN_SHUTTER = recognized(
    "HassTurnOff", ["cover.tapparella_cucina"], device_class="shutter", area="Cucina"
)


@pytest.fixture
def clock() -> Clock:
    return Clock()


def lane(*results: dict[str, Any] | None, language: Language = IT) -> FastLane:
    """A fast lane whose Home Assistant always recognizes `results`."""
    return FastLane(StubClient({"results": list(results)}), language)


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
    session = Session(role="adult")

    turn = await brain.handle(session, "accendi la luce della cucina")

    assert agent.heard == []
    assert turn.executed
    assert turn.speech == "Fatto: ho acceso Luce cucina."
    assert turn.agent is None
    assert turn.fast_lane is not None and turn.fast_lane.intent == "HassTurnOn"
    assert turn.plan is not None and turn.plan.source == "fast_lane"
    assert catalog.entities["light.cucina"].state == "on"
    # The agent will hear about it with the next sentence.
    assert notes(session) == [
        "(Already handled, not a request: the user said “accendi la luce della cucina” and I "
        f"understood it without you. Plan: Accendo Luce cucina. {DRY_RUN_OUTCOME})"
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
    session = Session(role="adult")

    turn = await brain.handle(session, "chiudi la tapparella della cucina")

    assert turn.awaiting_reply
    assert turn.speech == "Chiudo Tapparella cucina. Confermi?"
    assert not turn.executed

    turn = await brain.handle(session, "sì")

    assert turn.executed
    assert turn.speech == "Fatto: ho chiuso Tapparella cucina."
    assert agent.heard == []
    assert notes(session) == [
        "(Already handled, not a request: the user said “chiudi la tapparella della cucina” "
        f"and I understood it without you. Plan: Chiudo Tapparella cucina. {DRY_RUN_OUTCOME})"
    ]


async def test_refusing_a_fast_lane_plan_is_told_to_the_agent(
    catalog: Catalog, clock: Clock
) -> None:
    brain, _ = make_brain(
        catalog, SimulatedExecutor(lambda: catalog), clock, fast_lane=lane(CLOSE_KITCHEN_SHUTTER)
    )
    session = Session(role="adult")
    await brain.handle(session, "chiudi la tapparella della cucina")

    turn = await brain.handle(session, "no")

    assert turn.speech == "Va bene, non faccio niente."
    assert catalog.entities["cover.tapparella_cucina"].state == "open"
    assert notes(session) == [
        "(Already handled, not a request: the user said “chiudi la tapparella della cucina” "
        "and I understood it without you. Plan: Chiudo Tapparella cucina. Cancelled by the user.)"
    ]


async def test_policy_still_denies(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(
        catalog, SimulatedExecutor(lambda: catalog), clock, fast_lane=lane(CLOSE_KITCHEN_SHUTTER)
    )
    session = Session(role="guest")  # green actions only; blinds are yellow

    turn = await brain.handle(session, "chiudi la tapparella della cucina")

    assert turn.decision is not None and turn.decision.outcome is Outcome.DENY
    assert turn.speech.startswith("Non posso farlo: il ruolo 'guest' arriva al massimo")
    assert agent.heard == []
    assert catalog.entities["cover.tapparella_cucina"].state == "open"
    [note] = notes(session)
    assert "Denied by the safety policy" in note


async def test_a_risky_scene_still_needs_the_second_factor(catalog: Catalog, clock: Clock) -> None:
    # "esco di casa" (I'm going out): the scene also controls the lock, which Bartimaeus
    # cannot see.
    scene = recognized("HassTurnOn", ["scene.esco_di_casa"], name="Esco di casa")
    brain, _ = make_brain(
        catalog, SimulatedExecutor(lambda: catalog), clock, policy=RELAXED, fast_lane=lane(scene)
    )

    turn = await brain.handle(Session(role="adult"), "esco di casa")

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

    turn = await brain.handle(Session(role="adult"), "che temperatura c'è in soggiorno")

    assert agent.heard == ["che temperatura c'è in soggiorno"]
    assert turn.speech == "Ci sono 20 gradi e mezzo."
    assert turn.fast_lane is not None
    assert turn.fast_lane.reason == "Home Assistant did not recognize it"


async def test_a_new_command_instead_of_yes_cancels_the_agents_plan(
    catalog: Catalog, clock: Clock
) -> None:
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        AgentReply(plan=CLOSE_KITCHEN),
        policy=RELAXED,
        # HA does not recognize the first sentence, but it does the second.
        fast_lane=FastLane(_Sequence([None], [KITCHEN_LIGHT_ON]), IT),
    )
    session = Session(role="adult")
    turn = await brain.handle(session, "abbassa un po' la tapparella")
    assert turn.awaiting_reply

    turn = await brain.handle(session, "accendi la luce della cucina")

    assert turn.executed
    assert agent.heard == ["abbassa un po' la tapparella"]
    assert catalog.entities["cover.tapparella_cucina"].state == "open"
    assert outcome(session) == (
        "Cancelled: instead of confirming, the user said something else (see the message)."
    )
    [note] = notes(session)
    assert "“accendi la luce della cucina”" in note


async def test_undo_works_after_a_fast_lane_command(catalog: Catalog, clock: Clock) -> None:
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        policy=RELAXED,
        fast_lane=lane(KITCHEN_LIGHT_ON),
    )
    session = Session(role="adult")
    await brain.handle(session, "accendi la luce della cucina")

    turn = await brain.handle(session, "annulla")

    # Green like the command, so at once like the command.
    assert turn.speech == "Fatto: ho spento Luce cucina."
    assert turn.executed
    assert catalog.entities["light.cucina"].state == "off"
    assert agent.heard == []


async def test_audit_records_the_fast_lane(catalog: Catalog, clock: Clock, tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        AgentReply(text="Non so."),
        policy=RELAXED,
        audit=audit,
        fast_lane=FastLane(_Sequence([KITCHEN_LIGHT_ON], [None]), IT),
    )
    agent.model = "fake-model"  # type: ignore[attr-defined]
    session = Session(role="adult")
    await brain.handle(session, "accendi la luce della cucina")
    await brain.handle(session, "che ore sono")

    used, skipped = audit.read()
    assert used["plan"]["source"] == "fast_lane"
    assert used["fast_lane"]["used"] is True
    assert used["fast_lane"]["intent"] == "HassTurnOn"
    assert used["fast_lane"]["reason"] is None
    assert "agent" not in used
    assert skipped["fast_lane"] == {
        "used": False,
        "intent": None,
        "reason": "Home Assistant did not recognize it",
        "seconds": skipped["fast_lane"]["seconds"],
    }
    assert "agent" in skipped


async def test_english_fast_lane_command(catalog: Catalog, clock: Clock) -> None:
    fast_lane = lane(CLOSE_KITCHEN_SHUTTER, language=EN)
    brain, agent = make_brain(
        catalog, SimulatedExecutor(lambda: catalog), clock, language=EN, fast_lane=fast_lane
    )
    session = Session(role="adult")

    turn = await brain.handle(session, "close the kitchen blind")
    assert turn.speech == "I'll close Tapparella cucina. Shall I go ahead?"
    turn = await brain.handle(session, "yes")

    assert turn.speech == "Done: I closed Tapparella cucina."
    assert agent.heard == []
    assert notes(session) == [
        "(Already handled, not a request: the user said “close the kitchen blind” and I "
        f"understood it without you. Plan: I'll close Tapparella cucina. {DRY_RUN_OUTCOME})"
    ]


class _Sequence(StubClient):
    """A Home Assistant that recognizes the sentences in turn: one list of results per sentence."""

    def __init__(self, *answers: list[dict[str, Any] | None]) -> None:
        super().__init__()
        self.answers = list(answers)

    async def command(self, command_type: str, **payload: Any) -> Any:
        self.sent.append((command_type, payload))
        return {"results": self.answers.pop(0)}


async def test_a_misheard_name_is_always_confirmed(
    catalog: Catalog, clock: Clock, tmp_path: Path
) -> None:
    heard = "Chiudi tutte le tappadelle del piano di sopra."
    client = BySentence(
        {heard: MISHEARD, "Chiudi tutte le tapparella del piano di sopra.": UPSTAIRS_BLINDS}
    )
    audit = AuditLog(tmp_path / "audit.jsonl")
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        policy=RELAXED,  # even when green actions need no confirmation
        audit=audit,
        fast_lane=FastLane(client, IT),
    )
    agent.model = "fake-model"  # type: ignore[attr-defined]

    turn = await brain.handle(Session(role="adult"), heard)

    assert agent.heard == []
    # The correction is said: the user hears what was guessed.
    assert turn.speech == (
        "Ho inteso «tappadelle» come «tapparella». "
        "Chiudo Tapparella camera e Tapparella cameretta. Confermi?"
    )
    assert turn.awaiting_reply
    (entry,) = audit.read()
    assert entry["fast_lane"]["corrections"] == [["tappadelle", "tapparella"]]
    assert "ho inteso «tappadelle» come «tapparella»" in entry["policy"]["reasons"][-1]


async def test_a_name_said_in_full_needs_no_agent_and_no_extra_question(
    catalog: Catalog, clock: Clock, tmp_path: Path
) -> None:
    said = "Accendi la lampada del comodino."
    asked = "Accendi la Lampada comodino."
    client = BySentence({said: BEDSIDE_NOT_FOUND, asked: BEDSIDE_LAMP_ON})
    audit = AuditLog(tmp_path / "audit.jsonl")
    brain, agent = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        policy=RELAXED,
        audit=audit,
        fast_lane=FastLane(client, IT),
    )
    agent.model = "fake-model"  # type: ignore[attr-defined]

    turn = await brain.handle(Session(role="adult"), said)

    assert agent.heard == []
    # Not a guess, unlike a misheard name: a light runs at once, as it would by its name.
    assert turn.executed
    assert turn.speech == "Fatto: ho acceso Lampada comodino."
    (entry,) = audit.read()
    assert entry["fast_lane"]["used"] is True
    assert entry["fast_lane"]["asked_as"] == asked
    assert "corrections" not in entry["fast_lane"]


# --- The house memory ----------------------------------------------------------------

HEARD = "Chiudi tutte le tappadelle del piano di sopra."
CORRECTED = "Chiudi tutte le tapparella del piano di sopra."


def remembering_brain(
    catalog: Catalog, clock: Clock, memory: HouseMemory
) -> tuple[Any, BySentence]:
    client = BySentence({HEARD: MISHEARD, CORRECTED: UPSTAIRS_BLINDS})
    brain, _ = make_brain(
        catalog,
        SimulatedExecutor(lambda: catalog),
        clock,
        policy=RELAXED,
        fast_lane=FastLane(client, IT, memory=memory),
        memory=memory,
    )
    return brain, client


async def test_a_name_confirmed_twice_is_no_longer_asked(
    catalog: Catalog, clock: Clock, tmp_path: Path
) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    brain, _ = remembering_brain(catalog, clock, memory)

    for _ in range(2):
        session = Session(role="adult")
        asked = await brain.handle(session, HEARD)
        assert asked.awaiting_reply
        assert (await brain.handle(session, "sì")).executed

    assert memory.trusted("name") == {"tappadelle": "tapparella"}
    # The third time the house knows the word: no longer a guess. Blinds are
    # yellow, so the plain question stays, without "I took … for …".
    turn = await brain.handle(Session(role="adult"), HEARD)
    assert turn.speech == "Chiudo Tapparella camera e Tapparella cameretta. Confermi?"
    assert turn.fast_lane is not None and turn.fast_lane.learned == (("tappadelle", "tapparella"),)
    assert turn.plan is not None and turn.plan.assumptions == ()


async def test_a_no_makes_the_house_forget_a_name(
    catalog: Catalog, clock: Clock, tmp_path: Path
) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    brain, _ = remembering_brain(catalog, clock, memory)

    session = Session(role="adult")
    await brain.handle(session, HEARD)
    await brain.handle(session, "sì")
    assert len(memory) == 1
    session = Session(role="adult")
    await brain.handle(session, HEARD)
    await brain.handle(session, "no")

    assert len(memory) == 0


async def test_a_learned_name_still_needs_home_assistant(
    catalog: Catalog, clock: Clock, tmp_path: Path
) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    for _ in range(2):
        memory.confirm("name", "tappadelle", "tapparella")
    # Home Assistant does not understand the corrected sentence either.
    client = BySentence({HEARD: MISHEARD})
    lane = FastLane(client, IT, memory=memory)

    result = await lane.propose(HEARD, catalog)

    assert result.plan is None
    assert CORRECTED in client.sent


async def test_a_no_forgets_even_a_learned_name(
    catalog: Catalog, clock: Clock, tmp_path: Path
) -> None:
    memory = HouseMemory(tmp_path / "memory.json")
    for _ in range(2):
        memory.confirm("name", "tappadelle", "tapparella")
    brain, _ = remembering_brain(catalog, clock, memory)

    session = Session(role="adult")
    asked = await brain.handle(session, HEARD)
    assert asked.fast_lane is not None and asked.fast_lane.learned
    await brain.handle(session, "no")

    assert len(memory) == 0
