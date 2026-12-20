"""The setup's questions asked aloud: on `serve`, and from the setup's side."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog
from bartimaeus.ha.client import HAError
from bartimaeus.languages import get_language
from bartimaeus.setup.page import Question
from bartimaeus.setup.texts import setup_texts
from bartimaeus.setup.voice import WithVoice
from bartimaeus.setup_voice import SetupQuestionError, VoiceQuestion, choose
from tests.test_server import ADULT, Harness

IT = get_language("it")
ROLE = VoiceQuestion("Che ruolo do a Bruno?", "choice", {"adult": "adulto", "guest": "ospite"})
YES_NO = VoiceQuestion("Procedo?", "yes_no", {})


def test_what_an_answer_chooses() -> None:
    assert choose("ospite", ROLE, IT) == "guest"
    assert choose("Direi adulto.", ROLE, IT) == "adult"
    assert choose("Ospiti", ROLE, IT) == "guest"
    assert choose("boh", ROLE, IT) is None
    assert choose("adulto o ospite", ROLE, IT) is None
    assert choose("Sì.", YES_NO, IT) == "yes"
    assert choose("no", YES_NO, IT) == "no"
    assert choose("sì, ma solo in cucina", YES_NO, IT) is None


def test_a_question_must_be_askable() -> None:
    with pytest.raises(SetupQuestionError, match="'kind'"):
        VoiceQuestion.from_json({"text": "Il tuo nome?", "kind": "text"})
    with pytest.raises(SetupQuestionError, match="needs its options"):
        VoiceQuestion.from_json({"text": "Quale?", "kind": "choice"})
    assert VoiceQuestion.from_json({"text": " Procedo? ", "kind": "yes_no"}) == YES_NO


async def test_asked_answered_and_the_next_in_the_same_breath(
    catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bartimaeus.setup_voice.NEXT_QUESTION", 0.05)
    harness = Harness(catalog)
    voice = harness.service.setup_voice
    voice.ask(YES_NO)

    # Whatever is said first gets the question.
    first = await harness.say("Bartimeus", user_id=ADULT)
    assert (first["speech"], first["continue_conversation"]) == ("Procedo?", True)
    # Not an answer: asked again.
    again = await harness.say("come?", user_id=ADULT)
    assert again["speech"] == f"{IT.not_understood} Procedo?"
    # Someone else is not taken for the one answering.
    other = await harness.say("accendi la luce", user_id="someone-else")
    assert "Procedo?" not in other["speech"]

    async def next_question() -> None:
        while voice.answer is None:
            await asyncio.sleep(0)
        voice.ask(ROLE)

    asking = asyncio.create_task(next_question())
    answered = await harness.say("sì", user_id=ADULT)
    await asking
    assert voice.question == ROLE
    assert (answered["speech"], answered["continue_conversation"]) == (ROLE.text, True)
    assert (await harness.say("ospite", user_id=ADULT))["continue_conversation"] is False
    assert voice.answer == "guest"


async def test_no_next_question_ends_the_turn(
    catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bartimaeus.setup_voice.NEXT_QUESTION", 0.01)
    harness = Harness(catalog)
    harness.service.setup_voice.ask(YES_NO)
    await harness.say("Bartimeus")
    reply = await harness.say("no")
    assert reply["speech"] == setup_texts("it")("voice_answer_taken")
    assert reply["continue_conversation"] is False
    # And then Bartimaeus is itself again.
    assert not harness.service.setup_voice.active


class Page:
    """The page, as a script: answers after the voice had its chance, unless told not to."""

    def __init__(self, answer: str | None) -> None:
        self.texts = setup_texts("it")
        self.browser_language = "it"
        self.answer = answer
        self.said: list[str] = []

    def say(self, text: str) -> None:
        self.said.append(text)

    async def ask(self, question: Question) -> str:
        self.said.append(question.text)
        if self.answer is None:
            await asyncio.Future()
        for _ in range(5):
            await asyncio.sleep(0)
        return str(self.answer)


class Serve:
    def __init__(self, answers: list[dict[str, Any]] | Exception) -> None:
        self.answers = answers
        self.requests: list[tuple[str, dict[str, Any] | None]] = []

    async def __call__(
        self, method: str, url: str, secret: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        assert url == "http://127.0.0.1:8765/api/setup-question"
        assert secret == "s3cret"
        self.requests.append((method, body))
        if isinstance(self.answers, Exception):
            raise self.answers
        if method == "GET":
            return self.answers.pop(0) if self.answers else {"active": True, "answer": None}
        return {"active": method == "POST", "answer": None}


def talk(page: Page, serve: Serve) -> WithVoice:
    async def no_wait(seconds: float) -> None:
        await asyncio.sleep(0)

    return WithVoice(page, serve, "http://127.0.0.1:8765", "s3cret", sleep=no_wait)


ROLES = Question(
    "choice", "Che ruolo do a Bruno?", (("adult", "adulto: tutto"), ("guest", "ospite: poco"))
)


async def test_the_answer_aloud_counts_and_the_page_says_so() -> None:
    page, serve = Page(None), Serve([{"active": True, "answer": None}, {"answer": "guest"}])

    assert await talk(page, serve).ask(ROLES) == "guest"

    method, body = serve.requests[0]
    assert method == "POST"
    assert body == {
        "text": "Che ruolo do a Bruno?",
        "kind": "choice",
        "options": {"adult": "adulto", "guest": "ospite"},
    }
    assert page.said[-1] == "Risposta a voce: ospite: poco."


async def test_the_answer_on_the_page_stops_the_voice() -> None:
    page, serve = Page("yes"), Serve([])

    assert await talk(page, serve).ask(Question("yes_no", "Procedo?")) == "yes"
    assert serve.requests[-1] == ("DELETE", None)


async def test_without_serve_the_page_goes_on() -> None:
    page, serve = Page("no"), Serve(HAError("Bartimaeus answered 401"))

    assert await talk(page, serve).ask(Question("yes_no", "Procedo?")) == "no"
    assert [method for method, _ in serve.requests] == ["POST"]


async def test_written_answers_stay_on_the_page() -> None:
    page, serve = Page("sk-good"), Serve([])

    assert await talk(page, serve).ask(Question("secret", "La chiave?")) == "sk-good"
    assert serve.requests == []
