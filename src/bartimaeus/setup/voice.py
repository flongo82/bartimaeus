"""The setup's page, and Bartimaeus's voice for the questions answered aloud.

From the moment the voice works (see `bartimaeus.setup_voice`), every yes or
no and every choice is also put on `bartimaeus serve`, which asks it to the
first person who speaks to Bartimaeus. The page keeps showing everything;
whichever answer comes first counts, and the other side stops asking. If
Bartimaeus cannot be reached, the page alone goes on.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

from bartimaeus.ha.client import HAError
from bartimaeus.setup.page import Conversation, Question
from bartimaeus.setup.texts import SetupTexts
from bartimaeus.setup_voice import QUESTION_PATH

_LOGGER = logging.getLogger(__name__)

# Seconds between two looks at the answer aloud.
LOOK = 0.5

Request = Callable[..., Awaitable[dict[str, Any]]]


class WithVoice:
    """A `Conversation`: the page, and the voice for yes/no and choice questions."""

    def __init__(
        self,
        page: Conversation,
        request: Request,
        serve_url: str,
        secret: str,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.page = page
        self._request = request
        self._url = serve_url.rstrip("/") + QUESTION_PATH
        self._secret = secret
        self._sleep = sleep

    @property
    def texts(self) -> SetupTexts:
        return self.page.texts

    @texts.setter
    def texts(self, texts: SetupTexts) -> None:
        self.page.texts = texts

    @property
    def browser_language(self) -> str | None:
        return getattr(self.page, "browser_language", None)

    def say(self, text: str) -> None:
        self.page.say(text)

    async def ask(self, question: Question) -> str:
        if question.kind not in ("yes_no", "choice"):
            return await self.page.ask(question)
        spoken = {value: label.split(":")[0].strip() for value, label in question.options}
        body = {"text": question.text, "kind": question.kind, "options": spoken}
        try:
            await self._request("POST", self._url, self._secret, body)
        except (HAError, aiohttp.ClientError, OSError, TimeoutError) as err:
            _LOGGER.warning("Bartimaeus cannot ask aloud: %s", err)
            return await self.page.ask(question)
        on_page = asyncio.create_task(self.page.ask(question))
        aloud = asyncio.create_task(self._answer_aloud())
        try:
            done, _ = await asyncio.wait({on_page, aloud}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (on_page, aloud):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        if on_page in done:
            await self.stop()
            return on_page.result()
        answer = aloud.result()
        shown = dict(question.options).get(answer) or self.texts(
            "page_yes" if answer == "yes" else "page_no"
        )
        self.page.say(self.texts("voice_answered", answer=shown))
        return answer

    async def stop(self) -> None:
        """No more questions aloud: the setup ended."""
        with contextlib.suppress(HAError, aiohttp.ClientError, OSError, TimeoutError):
            await self._request("DELETE", self._url, self._secret)

    async def _answer_aloud(self) -> str:
        """The answer given aloud; if the voice stops asking, it waits forever
        (the page answers)."""
        while True:
            try:
                state = await self._request("GET", self._url, self._secret)
            except (HAError, aiohttp.ClientError, OSError, TimeoutError):
                state = {"active": True}
            if isinstance(state.get("answer"), str):
                return str(state["answer"])
            if not state.get("active"):
                await asyncio.Future()
            await self._sleep(LOOK)
