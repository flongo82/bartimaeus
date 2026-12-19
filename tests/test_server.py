"""The HTTP service for Home Assistant: secret, roles, conversations, errors."""

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bartimaeus.agent import AgentError, AgentReply
from bartimaeus.dialog import Brain
from bartimaeus.execution import DryRunExecutor
from bartimaeus.ha.catalog import Catalog
from bartimaeus.languages import Language, get_language
from bartimaeus.policy import PolicyConfig, load_policy
from bartimaeus.server import (
    CONVERSATION_PATH,
    MAX_TEXT,
    STATUS_PATH,
    RequestError,
    Service,
    Utterance,
    make_app,
)
from tests.test_dialog import CLOSE_KITCHEN, LIGHT_ON, OPEN_GARAGE, Clock, StubAgent

SECRET = "a-long-random-secret-for-the-tests-only"
ADULT = "0123456789abcdef0123456789abcdef"
IT = get_language("it")
EN = get_language("en")


class Harness:
    """A Service with stub agents, one for each language it is asked for."""

    def __init__(
        self,
        catalog: Catalog,
        *replies: AgentReply | Exception,
        policy: PolicyConfig | None = None,
        dry_run: bool = False,
    ) -> None:
        self.catalog = catalog
        self.replies = list(replies)
        self.policy = policy or replace(load_policy(), users={ADULT: "adult"})
        self.executor = DryRunExecutor()
        self.clock = Clock()
        self.agents: dict[str, StubAgent] = {}
        self.service = Service(self._brain_for, self.policy, IT, dry_run=dry_run, clock=self.clock)

    def _brain_for(self, language: Language) -> Brain:
        agent = FailingAgent(self.replies)
        self.agents[language.code] = agent
        return Brain(
            agent,  # type: ignore[arg-type]
            lambda: self.catalog,
            self.policy,
            self.executor,
            language=language,
            clock=self.clock,
        )

    async def say(self, text: str, **fields: Any) -> dict[str, Any]:
        fields.setdefault("conversation_id", "c1")
        return await self.service.reply(Utterance(text, **fields))


class FailingAgent(StubAgent):
    """A StubAgent whose replies can also be errors (Claude unreachable)."""

    def __init__(self, replies: list[AgentReply | Exception]) -> None:
        super().__init__()
        self.replies = replies  # type: ignore[assignment]

    async def respond(self, conversation: Any, text: str, catalog: Any, **kwargs: Any) -> Any:
        if self.replies and isinstance(self.replies[0], Exception):
            self.heard.append(text)
            raise self.replies.pop(0)  # type: ignore[misc]
        return await super().respond(conversation, text, catalog, **kwargs)


# --- The request ----------------------------------------------------------------------


def test_utterance_from_json() -> None:
    utterance = Utterance.from_json(
        {
            "text": "  accendi la luce  ",
            "conversation_id": "c1",
            "language": "it-IT",
            "user_id": ADULT,
            "device_id": "",
            "area": "Cucina",
            "something_else": 1,
        }
    )
    assert utterance == Utterance(
        "accendi la luce", conversation_id="c1", language="it-IT", user_id=ADULT, area="Cucina"
    )


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        ([], "JSON object"),
        ({}, "text missing"),
        ({"text": "   "}, "text missing"),
        ({"text": 3}, "text missing"),
        ({"text": "x" * (MAX_TEXT + 1)}, "longer than"),
        ({"text": "ciao", "user_id": 5}, "user_id must be a string"),
        ({"text": "ciao", "area": "x" * 201}, "area longer than"),
    ],
)
def test_utterance_refuses_what_is_not_a_sentence(data: Any, problem: str) -> None:
    with pytest.raises(RequestError, match=problem):
        Utterance.from_json(data)


# --- Roles and conversations -----------------------------------------------------------


async def test_role_comes_from_the_policy_users(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(plan=LIGHT_ON), AgentReply(plan=LIGHT_ON))

    await harness.say("accendi la luce", user_id=ADULT)
    await harness.say("accendi la luce", user_id="someone-else", conversation_id="c2")

    roles = sorted(c.session.role or "" for c in harness.service._conversations.values())
    assert roles == ["adult", "guest"]


async def test_a_satellite_speaks_for_nobody_and_gets_the_default_role(catalog: Catalog) -> None:
    # The kitchen shutter is yellow: too much for a guest.
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN), AgentReply(plan=CLOSE_KITCHEN))

    guest = await harness.say("chiudi la tapparella", device_id="satellite")
    adult = await harness.say("chiudi la tapparella", user_id=ADULT, conversation_id="c2")

    assert guest["outcome"] == "denied"
    assert not guest["continue_conversation"]
    assert adult["outcome"] == "confirm"
    assert adult["continue_conversation"]


async def test_unknown_user_is_reported_once(
    catalog: Catalog, caplog: pytest.LogCaptureFixture
) -> None:
    harness = Harness(catalog, AgentReply(text="Ciao."), AgentReply(text="Ciao."))

    await harness.say("ciao", user_id="stranger")
    await harness.say("ciao", user_id="stranger")

    reports = [r for r in caplog.records if "stranger" in r.getMessage()]
    assert len(reports) == 1
    assert "[users]" in reports[0].getMessage()


async def test_confirmation_continues_in_the_same_conversation(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN))

    question = await harness.say("chiudi la tapparella", user_id=ADULT)
    answer = await harness.say("sì", user_id=ADULT)

    assert question == {
        "speech": "Chiudo Tapparella cucina. Confermi?",
        "continue_conversation": True,
        "outcome": "confirm",
        "expects": "yes_no",
        "conversation_id": "c1",
        "language": "it",
    }
    assert answer["speech"] == "Fatto: ho chiuso Tapparella cucina."
    assert answer["outcome"] == "executed"
    assert not answer["continue_conversation"]
    assert answer["expects"] == "nothing"
    assert harness.executor.executed == [CLOSE_KITCHEN]


@pytest.mark.parametrize(
    "intruder",
    [
        {"user_id": "someone-else"},
        {"user_id": None},
        {"user_id": ADULT, "device_id": "another-device"},
        {"user_id": ADULT, "language": "en"},
    ],
)
async def test_nobody_else_can_answer_a_confirmation(
    catalog: Catalog, intruder: dict[str, Any]
) -> None:
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN), AgentReply(text="Come?"))

    await harness.say("chiudi la tapparella", user_id=ADULT, device_id="phone")
    other = await harness.say("sì", **intruder)

    # The same conversation ID, but not the same speaker: another conversation,
    # where "yes" answers nothing.
    assert other["outcome"] == "reply"
    assert harness.executor.executed == []
    answer = await harness.say("sì", user_id=ADULT, device_id="phone")
    assert answer["outcome"] == "executed"


async def test_an_answer_in_a_new_conversation_answers_the_waiting_question(
    catalog: Catalog,
) -> None:
    # Home Assistant's Android app could not read the reply, lost the
    # conversation, and sent the yes in a new one.
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN))

    await harness.say("chiudi la tapparella", user_id=ADULT, device_id="phone")
    harness.clock.now += 10
    answer = await harness.say("sì", conversation_id="c2", user_id=ADULT, device_id="phone")

    assert answer["outcome"] == "executed"
    assert answer["conversation_id"] == "c2"
    assert harness.executor.executed == [CLOSE_KITCHEN]


async def test_an_unclear_answer_in_a_new_conversation_is_asked_again(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN))

    await harness.say("chiudi la tapparella", user_id=ADULT, device_id="phone")
    again = await harness.say("Gatto.", conversation_id="c2", user_id=ADULT, device_id="phone")

    # Not a new request for the agent: the same question, once more.
    assert again["outcome"] == "confirm"
    assert again["expects"] == "yes_no"
    assert harness.agents["it"].heard == ["chiudi la tapparella"]


@pytest.mark.parametrize(
    "intruder",
    [
        {"user_id": "someone-else", "device_id": "phone"},
        {"user_id": None, "device_id": "phone"},
        {"user_id": ADULT, "device_id": "another-device"},
        {"user_id": ADULT, "device_id": "phone", "language": "en"},
    ],
)
async def test_nobody_else_answers_a_question_from_a_new_conversation(
    catalog: Catalog, intruder: dict[str, Any]
) -> None:
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN), AgentReply(text="Come?"))

    await harness.say("chiudi la tapparella", user_id=ADULT, device_id="phone")
    other = await harness.say("sì", conversation_id="c2", **intruder)

    assert other["outcome"] == "reply"
    assert harness.executor.executed == []


async def test_a_speaker_nobody_can_name_never_answers_from_a_new_conversation(
    catalog: Catalog,
) -> None:
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN), AgentReply(text="Come?"))

    await harness.say("chiudi la tapparella")
    other = await harness.say("sì", conversation_id="c2")

    assert other["outcome"] == "reply"
    assert harness.executor.executed == []


async def test_an_expired_question_is_not_answered_from_a_new_conversation(
    catalog: Catalog,
) -> None:
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN), AgentReply(text="Come?"))

    await harness.say("chiudi la tapparella", user_id=ADULT, device_id="phone")
    harness.clock.now += 31
    late = await harness.say("sì", conversation_id="c2", user_id=ADULT, device_id="phone")

    assert late["outcome"] == "reply"
    assert harness.executor.executed == []


async def test_the_agents_question_is_answered_from_a_new_conversation(catalog: Catalog) -> None:
    harness = Harness(
        catalog,
        AgentReply(text="Quale luce? Ho quella della cucina e il comodino."),
        AgentReply(text="Va bene."),
    )

    await harness.say("accendi la luce", user_id=ADULT, device_id="phone")
    await harness.say("la cucina", conversation_id="c2", user_id=ADULT, device_id="phone")
    harness.clock.now += 31
    await harness.say("ciao", conversation_id="c3", user_id=ADULT, device_id="phone")

    first, second, third = harness.service._conversations.values()
    # The answer joins the question's conversation; with nothing waiting, a new one starts.
    assert first is second
    assert third is not first


async def test_while_home_assistant_is_away_nothing_is_tried(catalog: Catalog) -> None:
    reachable = True
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN))
    harness.service._house_reachable = lambda: reachable

    await harness.say("chiudi la tapparella", user_id=ADULT)
    reachable = False
    away = await harness.say("sì", user_id=ADULT)

    assert away["speech"] == IT.unavailable
    assert (away["outcome"], away["continue_conversation"]) == ("error", False)
    assert harness.executor.executed == []
    # The confirmation kept waiting.
    reachable = True
    answer = await harness.say("sì", user_id=ADULT)
    assert answer["outcome"] == "executed"


async def test_idle_conversations_are_forgotten(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(text="Ciao."), AgentReply(text="Ciao."))
    await harness.say("ciao", user_id=ADULT)
    [first] = harness.service._conversations.values()

    harness.clock.now += 599
    await harness.say("ciao", user_id=ADULT)
    assert list(harness.service._conversations.values()) == [first]

    harness.clock.now += 600
    harness.service._forget_idle(harness.clock.now)
    assert harness.service._conversations == {}


async def test_past_the_maximum_the_longest_idle_conversation_goes(catalog: Catalog) -> None:
    harness = Harness(catalog, *[AgentReply(text="Ciao.")] * 3)
    harness.service._max = 2
    for n in range(3):
        harness.clock.now += 1
        await harness.say("ciao", conversation_id=f"c{n}")

    assert [key[0] for key in harness.service._conversations] == ["c1", "c2"]


async def test_conversation_id_is_made_up_when_missing(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(text="Ciao."))
    reply = await harness.service.reply(Utterance("ciao"))
    assert len(reply["conversation_id"]) == 32


async def test_area_follows_the_device(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(text="Ciao."), AgentReply(text="Ciao."))
    await harness.say("ciao", user_id=ADULT, area="Cucina")
    await harness.say("ciao", user_id=ADULT, area="Soggiorno")
    [conversation] = harness.service._conversations.values()
    assert conversation.session.area == "Soggiorno"


# --- Language ------------------------------------------------------------------------------


async def test_the_pipeline_language_wins(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(plan=CLOSE_KITCHEN))
    reply = await harness.say("close the kitchen shutter", user_id=ADULT, language="en-GB")
    assert reply["language"] == "en"
    assert reply["speech"].endswith("Shall I go ahead?")
    assert set(harness.agents) == {"en"}


async def test_a_language_bartimaeus_does_not_speak_falls_back(
    catalog: Catalog, caplog: pytest.LogCaptureFixture
) -> None:
    harness = Harness(catalog, AgentReply(text="Ciao."))
    reply = await harness.say("hallo", language="de")
    assert reply["language"] == "it"
    assert "'de'" in caplog.text


# --- What is said ----------------------------------------------------------------------------


async def test_dry_run_says_so_once_to_each_speaker(catalog: Catalog) -> None:
    harness = Harness(
        catalog,
        AgentReply(plan=CLOSE_KITCHEN),
        AgentReply(plan=CLOSE_KITCHEN),
        AgentReply(plan=CLOSE_KITCHEN),
        dry_run=True,
    )
    await harness.say("chiudi la tapparella", user_id=ADULT)
    answer = await harness.say("sì", user_id=ADULT)
    assert answer["speech"] == (
        "Fatto: ho chiuso Tapparella cucina. Era solo una prova: in realtà non ho fatto niente."
    )

    # The same person knows by now, even in a new conversation.
    await harness.say("chiudi la tapparella", user_id=ADULT, conversation_id="another")
    answer = await harness.say("sì", user_id=ADULT, conversation_id="another")
    assert answer["speech"] == "Fatto: ho chiuso Tapparella cucina."

    # From another device it is said again: someone else may be speaking.
    await harness.say("chiudi la tapparella", user_id=ADULT, device_id="phone", conversation_id="3")
    answer = await harness.say("sì", user_id=ADULT, device_id="phone", conversation_id="3")
    assert answer["speech"].endswith("Era solo una prova: in realtà non ho fatto niente.")


async def test_red_actions_are_denied_without_a_second_factor(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(plan=OPEN_GARAGE))
    # At once: a yes could not be enough, so none is asked for.
    answer = await harness.say("apri il garage", user_id=ADULT)
    assert answer["speech"] == IT.no_second_factor
    assert answer["outcome"] == "cancelled"
    assert not answer["continue_conversation"]
    assert harness.executor.executed == []


async def test_a_question_keeps_the_microphone_open(catalog: Catalog) -> None:
    harness = Harness(catalog, AgentReply(text="Quale luce? Ho quella della cucina e il comodino."))
    answer = await harness.say("accendi la luce", user_id=ADULT)
    assert answer["outcome"] == "reply"
    assert answer["continue_conversation"]
    assert answer["expects"] == "answer"


async def test_an_error_is_said_and_the_text_is_not_logged(
    catalog: Catalog, caplog: pytest.LogCaptureFixture
) -> None:
    harness = Harness(catalog, AgentError("Claude is unreachable"), AgentReply(text="Ciao."))

    reply = await harness.say("disattiva l'allarme con il codice 1234", user_id=ADULT)

    assert reply["speech"] == IT.unavailable
    assert reply["outcome"] == "error"
    assert not reply["continue_conversation"]
    assert "1234" not in caplog.text
    # An error that was foreseen: one line, without the traceback.
    [record] = [r for r in caplog.records if r.name == "bartimaeus.server"]
    assert record.getMessage() == "No reply in conversation c1: Claude is unreachable"
    assert record.exc_info is None
    # The conversation goes on.
    assert (await harness.say("ciao", user_id=ADULT))["speech"] == "Ciao."


# --- HTTP ----------------------------------------------------------------------------------


@pytest.fixture
async def http(catalog: Catalog) -> AsyncIterator[tuple[TestClient[Any, Any], Harness]]:
    harness = Harness(catalog, AgentReply(text="Ci sono 20 gradi."))
    async with TestClient(TestServer(make_app(harness.service, SECRET))) as client:
        yield client, harness


AUTH = {"Authorization": f"Bearer {SECRET}"}


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": SECRET},
        {"Authorization": f"Basic {SECRET}"},
        {"Authorization": f"Bearer {SECRET}x"},
    ],
)
async def test_without_the_secret_nothing(
    http: tuple[TestClient[Any, Any], Harness], headers: dict[str, str]
) -> None:
    client, harness = http
    for method, path in (("POST", CONVERSATION_PATH), ("GET", STATUS_PATH), ("GET", "/x")):
        response = await client.request(method, path, json={"text": "ciao"}, headers=headers)
        assert response.status == 401
        assert await response.json() == {"error": "unauthorized"}
    assert harness.agents == {}


async def test_a_sentence_over_http(http: tuple[TestClient[Any, Any], Harness]) -> None:
    client, _ = http
    response = await client.post(
        CONVERSATION_PATH,
        json={"text": "che temperatura c'è?", "conversation_id": "c1", "user_id": ADULT},
        headers=AUTH,
    )
    assert response.status == 200
    assert await response.json() == {
        "speech": "Ci sono 20 gradi.",
        "continue_conversation": False,
        "outcome": "reply",
        "expects": "nothing",
        "conversation_id": "c1",
        "language": "it",
    }


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"not json", 400),
        (b'{"text": ""}', 400),
        (b'{"text": "' + b"x" * 20_000 + b'"}', 413),
    ],
)
async def test_bad_requests(
    http: tuple[TestClient[Any, Any], Harness], body: bytes, status: int
) -> None:
    client, harness = http
    response = await client.post(CONVERSATION_PATH, data=body, headers=AUTH)
    assert response.status == status
    assert harness.agents == {}


async def test_status(http: tuple[TestClient[Any, Any], Harness]) -> None:
    client, _ = http
    response = await client.get(STATUS_PATH, headers=AUTH)
    assert response.status == 200
    data = await response.json()
    assert data["name"] == "bartimaeus"
    assert data["language"] == "it"
    assert data["languages"] == ["en", "it"]
    assert data["dry_run"] is False


async def test_an_unexpected_error_keeps_its_traceback(
    catalog: Catalog, caplog: pytest.LogCaptureFixture
) -> None:
    harness = Harness(catalog, RuntimeError("a bug"))
    reply = await harness.say("ciao", user_id=ADULT)
    assert reply["outcome"] == "error"
    [record] = [r for r in caplog.records if r.name == "bartimaeus.server"]
    assert record.exc_info is not None
