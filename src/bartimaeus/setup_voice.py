"""The setup's questions, asked aloud too, once the voice works.

`bartimaeus setup` goes on in its page, but from the moment Home Assistant
has Bartimaeus's voice pipeline, the questions that can be answered aloud (a
yes or a no, a choice among a few) are also put on `bartimaeus serve`: the
next sentence anyone says to Bartimaeus is answered with the question, and
the sentence after that is the answer, if it is one of the options; else the
question is asked again. Whoever spoke first keeps the conversation. After an
answer, Bartimaeus waits a moment for the setup's next question, to ask it
in the same breath. Nothing else happens to those sentences: no plan, no
agent, nothing executed. The first answer counts, aloud or on the page.
"""

from __future__ import annotations

import asyncio
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from bartimaeus.dialog import parse_yes_no
from bartimaeus.languages import Language

QUESTION_PATH = "/api/setup-question"
# Seconds to wait, after an answer, for the setup's next question.
NEXT_QUESTION = 3.0
# A question nobody answered stops being asked aloud after this many seconds.
LIFETIME = 900.0
# How close a sentence must be to an option said alone.
CLOSE = 0.8
MAX_TEXT = 1000
MAX_OPTIONS = 12


class SetupQuestionError(ValueError):
    """A question that cannot be asked aloud."""


@dataclass(frozen=True)
class VoiceQuestion:
    text: str
    kind: str  # "yes_no" or "choice"
    # For "choice": value -> what to say to choose it.
    options: Mapping[str, str]

    @classmethod
    def from_json(cls, data: Any) -> VoiceQuestion:
        if not isinstance(data, Mapping):
            raise SetupQuestionError("the body must be a JSON object")
        text, kind, options = data.get("text"), data.get("kind"), data.get("options") or {}
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            raise SetupQuestionError("'text' must be a sentence")
        if kind not in ("yes_no", "choice"):
            raise SetupQuestionError("'kind' must be 'yes_no' or 'choice'")
        if not isinstance(options, Mapping) or len(options) > MAX_OPTIONS:
            raise SetupQuestionError("'options' must be an object of a few options")
        if kind == "choice" and not options:
            raise SetupQuestionError("a choice needs its options")
        if not all(isinstance(k, str) and isinstance(v, str) and v for k, v in options.items()):
            raise SetupQuestionError("each option is a value and what to say to choose it")
        return cls(text.strip(), kind, dict(options))


class SetupVoice:
    """The question the setup is asking aloud, if any, and its answer."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.question: VoiceQuestion | None = None
        self.answer: str | None = None
        self._asked_at = 0.0
        self._spoken = False
        self._speaker: tuple[str | None, str | None] | None = None
        self._new = asyncio.Event()

    def ask(self, question: VoiceQuestion) -> None:
        self.question, self.answer = question, None
        self._asked_at, self._spoken = self._clock(), False
        self._new.set()

    def clear(self) -> None:
        """The setup ended, or the question was answered on the page."""
        self.question = None
        self._new.clear()

    def state(self) -> dict[str, Any]:
        return {"active": self.active, "answer": self.answer}

    @property
    def active(self) -> bool:
        return self.question is not None and self._clock() - self._asked_at < LIFETIME

    def takes(self, speaker: tuple[str | None, str | None]) -> bool:
        """Whether this speaker's sentence goes to the question (the first one keeps it)."""
        if not self.active:
            return False
        if self._speaker is None:
            self._speaker = speaker
        return speaker == self._speaker

    async def reply(
        self, text: str, language: Language, *, again: str, taken: str
    ) -> tuple[str, bool]:
        """What to say, and whether to listen again."""
        question = self.question
        assert question is not None
        if not self._spoken:
            self._spoken = True
            return question.text, True
        value = choose(text, question, language)
        if value is None:
            return f"{again} {question.text}", True
        self.answer, self.question = value, None
        self._new.clear()
        try:
            await asyncio.wait_for(self._new.wait(), NEXT_QUESTION)
        except TimeoutError:
            return taken, False
        if self.question is None:
            return taken, False
        self._spoken = True
        return self.question.text, True


def choose(text: str, question: VoiceQuestion, language: Language) -> str | None:
    """The option the sentence chooses; None if it chooses none, or more than one."""
    if question.kind == "yes_no":
        yes = parse_yes_no(text, language)
        return None if yes is None else ("yes" if yes else "no")
    said = _normalized(text)
    found = {
        value
        for value, words in question.options.items()
        if f" {_normalized(words)} " in f" {said} "
        or SequenceMatcher(None, said, _normalized(words)).ratio() >= CLOSE
    }
    return found.pop() if len(found) == 1 else None


def _normalized(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    letters = "".join(c if c.isalnum() else " " for c in decomposed if not unicodedata.combining(c))
    return " ".join(letters.split())
