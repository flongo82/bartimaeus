"""The HTTP service for Home Assistant: `bartimaeus serve`.

Home Assistant's Bartimaeus integration (`custom_components/bartimaeus`) is
a conversation agent: what reaches Assist, typed in the app or spoken to a
satellite and turned into text by speech recognition, comes here as text,
with who said it and from which device and room. The reply is the sentence
to say, and whether to listen again because a question waits for its answer.

    POST /api/conversation  {"text", "conversation_id", "language",
                             "user_id", "device_id", "area"}
                        ->  {"speech", "continue_conversation", "outcome",
                             "expects", "conversation_id", "language"}

"expects" says what the next sentence should be: "yes_no" (a confirmation),
"answer" (any other question) or "nothing". A voice client can use it, for
example, to wait less for the end of a yes than of a whole sentence.
    GET  /api/status    ->  {"name", "version", "language", "languages", "dry_run"}
    POST /api/warm-up   {"lines": [{"say", "kind"}]}  ->  how it goes (see below)
    GET  /api/warm-up   ->  {"active", "lines", "heard": [{"say", "heard", "learned"}]}
    DELETE /api/warm-up ->  the same, after stopping it

The warm-up (see `bartimaeus.warm_up`) is started by `bartimaeus setup`:
while it is on, sentences are compared with the ones the user was asked to
say, and nothing is executed.

What keeps it safe:
- every request carries the shared secret (BARTIMAEUS_SECRET) as a bearer
  token, compared in constant time; without it there is only a 401;
- Home Assistant says who is speaking, the policy says what they may do: the
  role comes from the policy's [users] table, by HA user ID, and whoever is
  not there gets the default role, voice satellites included;
- a conversation belongs to the user, device and language that started it:
  the same conversation ID from anyone else starts another conversation, so
  nobody can answer someone else's confirmation;
- an answer that comes in a new conversation goes to the question still
  waiting from the same user, device and language: some clients lose the
  conversation ID between the question and the answer. Never for a speaker
  Home Assistant names neither by user nor by device;
- there is no second factor yet, so red actions are denied;
- the text of a sentence never goes into this module's logs (it may hold a
  code): the audit log has it, with the codes masked.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

from bartimaeus import __version__
from bartimaeus.agent import AgentError
from bartimaeus.dialog import Brain, Session
from bartimaeus.ha.client import HAError
from bartimaeus.languages import (
    Language,
    UnsupportedLanguage,
    available_languages,
    get_language,
)
from bartimaeus.memory import HouseMemory
from bartimaeus.policy import PolicyConfig
from bartimaeus.setup.texts import setup_texts
from bartimaeus.setup_voice import QUESTION_PATH, SetupVoice, VoiceQuestion
from bartimaeus.warm_up import Prompts, WarmUp, WarmUpError, WarmUps, lines_from_json

_LOGGER = logging.getLogger(__name__)

CONVERSATION_PATH = "/api/conversation"
STATUS_PATH = "/api/status"
WARM_UP_PATH = "/api/warm-up"
DEFAULT_PORT = 8765

# Longer than this, it is not a sentence said to a voice assistant.
MAX_TEXT = 1000
MAX_FIELD = 200
MAX_BODY = 16 * 1024
# A conversation nobody speaks in for this long is forgotten, like the undo window.
CONVERSATION_TTL = 600.0
# Past this many, the conversations idle for longest are forgotten first.
MAX_CONVERSATIONS = 200
# One of the agent's questions still waits for its answer from a new conversation
# for this long; a confirmation, until it expires.
ANSWER_WINDOW = 30.0

_FIELDS = ("conversation_id", "language", "user_id", "device_id", "area")


class RequestError(ValueError):
    """A request that does not say what it should."""


@dataclass(frozen=True)
class Utterance:
    """A sentence from Home Assistant, with who said it and from where."""

    text: str
    conversation_id: str | None = None
    # The Assist pipeline's language ("it", "en-US").
    language: str | None = None
    # Home Assistant's user; None for a voice satellite, which speaks for nobody.
    user_id: str | None = None
    device_id: str | None = None
    # The name of the room the device is in, as Home Assistant calls it.
    area: str | None = None

    @classmethod
    def from_json(cls, data: Any) -> Utterance:
        if not isinstance(data, Mapping):
            raise RequestError("the body must be a JSON object")
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RequestError("text missing")
        if len(text) > MAX_TEXT:
            raise RequestError(f"text longer than {MAX_TEXT} characters")
        values: dict[str, str | None] = {}
        for name in _FIELDS:
            value = data.get(name)
            if value is not None:
                if not isinstance(value, str):
                    raise RequestError(f"{name} must be a string")
                if len(value) > MAX_FIELD:
                    raise RequestError(f"{name} longer than {MAX_FIELD} characters")
                value = value.strip() or None
            values[name] = value
        return cls(text=text.strip(), **values)


# Conversation ID, user, device, language.
_Key = tuple[str, str | None, str | None, str]


@dataclass
class _Conversation:
    session: Session
    brain: Brain
    last_used: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Service:
    """Bartimaeus behind the HTTP API: a conversation for each speaker, device and language."""

    def __init__(
        self,
        brain_for: Callable[[Language], Brain],
        policy: PolicyConfig,
        language: Language,
        *,
        dry_run: bool,
        clock: Callable[[], float] = time.monotonic,
        conversation_ttl: float = CONVERSATION_TTL,
        max_conversations: int = MAX_CONVERSATIONS,
        house_reachable: Callable[[], bool] | None = None,
        memory: HouseMemory | None = None,
        policy_source: Callable[[], PolicyConfig] | None = None,
    ) -> None:
        # Builds the Brain for a language; each is built once, the first time it is needed.
        self._brain_for = brain_for
        self._brains: dict[str, Brain] = {}
        self._policy = policy
        # The policy as it is now, if it can change while the service runs.
        self._policy_source = policy_source
        # Spoken when the pipeline's language is missing or not one Bartimaeus speaks.
        self.language = language
        self.dry_run = dry_run
        self._clock = clock
        self._ttl = conversation_ttl
        self._max = max_conversations
        self._conversations: dict[_Key, _Conversation] = {}
        # False while the connection with Home Assistant is down: nothing could be
        # done, and asking the agent would only cost time and money.
        self._house_reachable = house_reachable
        self._reported: set[str] = set()
        # Speakers (HA user, device) already told that nothing really runs.
        self._told_dry_run: set[tuple[str | None, str | None]] = set()
        # What the warm-up teaches goes into the house memory: none, no warm-up.
        self.warm_ups = WarmUps(memory)
        # The setup's question asked aloud, if any (see `setup_voice`).
        self.setup_voice = SetupVoice(clock=clock)

    def status(self) -> dict[str, Any]:
        return {
            "name": "bartimaeus",
            "version": __version__,
            "language": self.language.code,
            "languages": list(available_languages()),
            "dry_run": self.dry_run,
        }

    async def reply(self, utterance: Utterance) -> dict[str, Any]:
        self._follow_policy()
        language = self._language(utterance.language)
        conversation_id = utterance.conversation_id or uuid.uuid4().hex
        if self._house_reachable is not None and not self._house_reachable():
            _LOGGER.warning(
                "Home Assistant is not connected: conversation %s waits", conversation_id
            )
            # Whatever waited for an answer keeps waiting, until it expires.
            return {
                "speech": language.unavailable,
                "continue_conversation": False,
                "outcome": "error",
                "expects": "nothing",
                "conversation_id": conversation_id,
                "language": language.code,
            }
        if self.setup_voice.takes((utterance.user_id, utterance.device_id)):
            # The setup's question: only its answer is taken, nothing is executed.
            speech, listen = await self.setup_voice.reply(
                utterance.text,
                language,
                again=language.not_understood,
                taken=setup_texts(language.code)("voice_answer_taken"),
            )
            return {
                "speech": speech,
                "continue_conversation": listen,
                "outcome": "reply",
                "expects": _expects("reply", listen),
                "conversation_id": conversation_id,
                "language": language.code,
            }
        warm_up = self.warm_ups.current
        if warm_up is not None and warm_up.takes((utterance.user_id, utterance.device_id)):
            # Compared with what the user was asked to say; nothing is executed.
            speech, listen = warm_up.reply(utterance.text)
            return {
                "speech": speech,
                "continue_conversation": listen,
                "outcome": "reply",
                "expects": _expects("reply", listen),
                "conversation_id": conversation_id,
                "language": language.code,
            }
        conversation = self._conversation(utterance, conversation_id, language)
        async with conversation.lock:
            # A phone moves from room to room; a satellite's room can be changed in HA.
            conversation.session.area = utterance.area
            try:
                turn = await conversation.brain.handle(conversation.session, utterance.text)
            except Exception as err:
                # Without the text: it may hold a code. The audit log has it, masked.
                if isinstance(err, AgentError | HAError):
                    _LOGGER.error("No reply in conversation %s: %s", conversation_id, err)
                else:
                    _LOGGER.exception("No reply in conversation %s", conversation_id)
                speech, outcome, listen = language.unavailable, "error", False
            else:
                speech, outcome, listen = turn.speech, turn.outcome, turn.awaiting_reply
                speaker = (utterance.user_id, utterance.device_id)
                if turn.executed and self.dry_run and speaker not in self._told_dry_run:
                    # Once for each speaker: after that they know, and hearing it
                    # at every command only wastes their time.
                    self._told_dry_run.add(speaker)
                    speech = f"{speech} {language.dry_run}"
            conversation.last_used = self._clock()
        return {
            "speech": speech,
            "continue_conversation": listen,
            "outcome": outcome,
            "expects": _expects(outcome, listen),
            "conversation_id": conversation_id,
            "language": language.code,
        }

    def start_warm_up(self, lines_data: Any) -> WarmUp:
        """Start a warm-up, in place of the one going on if any."""
        if self.warm_ups.memory is None:
            raise WarmUpError("no house memory here (the sample house): no warm-up")
        texts = setup_texts(self.language.code)
        warm_up = WarmUp(
            lines_from_json(lines_data),
            self.warm_ups.memory,
            self.language,
            Prompts(next=texts("warm_up_next", line="{line}"), done=texts("warm_up_done")),
            clock=self._clock,
        )
        self.warm_ups.current = warm_up
        return warm_up

    def warm_up_progress(self) -> dict[str, Any]:
        current = self.warm_ups.current
        if current is None:
            return {"active": False, "lines": [], "heard": []}
        return current.progress()

    def _language(self, tag: str | None) -> Language:
        if tag:
            try:
                return get_language(tag)
            except UnsupportedLanguage:
                if tag not in self._reported:
                    self._reported.add(tag)
                    _LOGGER.warning(
                        "Bartimaeus doesn't speak %r: it answers in %s", tag, self.language.name
                    )
        return self.language

    def _conversation(
        self, utterance: Utterance, conversation_id: str, language: Language
    ) -> _Conversation:
        now = self._clock()
        self._forget_idle(now)
        key = (conversation_id, utterance.user_id, utterance.device_id, language.code)
        conversation = self._conversations.get(key)
        if conversation is None:
            conversation = self._waiting(key, now)
            if conversation is not None:
                _LOGGER.debug("Conversation %s answers a question asked in another", key[0])
            else:
                session = Session(role=self._role(utterance.user_id), area=utterance.area)
                conversation = _Conversation(session, self._brain(language), last_used=now)
            self._conversations[key] = conversation
        return conversation

    def _waiting(self, key: _Key, now: float) -> _Conversation | None:
        """The latest conversation of the same speaker with a question still waiting."""
        speaker = key[1:]
        if speaker[0] is None and speaker[1] is None:
            # Nobody Home Assistant can name: it could be anyone.
            return None
        found = None
        for other, conversation in self._conversations.items():
            if other[1:] != speaker:
                continue
            session = conversation.session
            if session.pending is not None:
                waiting = now <= session.pending.expires_at
            else:
                waiting = session.question and now - conversation.last_used <= ANSWER_WINDOW
            if waiting and (found is None or conversation.last_used > found.last_used):
                found = conversation
        return found

    def _forget_idle(self, now: float) -> None:
        idle = [
            (key, conversation)
            for key, conversation in self._conversations.items()
            if not conversation.lock.locked()
        ]
        for key, conversation in idle:
            if now - conversation.last_used >= self._ttl:
                del self._conversations[key]
        # Room for one more.
        excess = len(self._conversations) - self._max + 1
        if excess > 0:
            remaining = [(k, c) for k, c in idle if k in self._conversations]
            remaining.sort(key=lambda item: item[1].last_used)
            for key, _ in remaining[:excess]:
                del self._conversations[key]

    def _follow_policy(self) -> None:
        """Roles and risks as the setup saved them last, for every conversation."""
        if self._policy_source is None:
            return
        policy = self._policy_source()
        if policy is self._policy:
            return
        self._policy = policy
        for brain in self._brains.values():
            brain.use_policy(policy)
        for (_, user_id, _, _), conversation in self._conversations.items():
            conversation.session.role = self._role(user_id)

    def _role(self, user_id: str | None) -> str:
        role = self._policy.user_role(user_id).name
        if user_id and user_id not in self._policy.users and user_id not in self._reported:
            self._reported.add(user_id)
            _LOGGER.warning(
                "Home Assistant user %s is not in the policy's [users]: role %s. "
                "To give them another role, add it there.",
                user_id,
                role,
            )
        return role

    def _brain(self, language: Language) -> Brain:
        if language.code not in self._brains:
            brain = self._brain_for(language)
            if self._policy_source is not None:
                brain.use_policy(self._policy)
            self._brains[language.code] = brain
        return self._brains[language.code]


Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def make_app(service: Service, secret: str) -> web.Application:
    """The aiohttp application: every route wants the secret."""
    expected = secret.encode()

    @web.middleware
    async def authenticate(request: web.Request, handler: Handler) -> web.StreamResponse:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), expected):
            _LOGGER.warning("Request without the right secret, from %s", request.remote)
            return web.json_response({"error": "unauthorized"}, status=401)
        return await handler(request)

    async def conversation(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except ValueError:
            return web.json_response({"error": "the body must be JSON"}, status=400)
        try:
            utterance = Utterance.from_json(data)
        except RequestError as err:
            return web.json_response({"error": str(err)}, status=400)
        return web.json_response(await service.reply(utterance))

    async def status(request: web.Request) -> web.Response:
        return web.json_response(service.status())

    async def start_warm_up(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except ValueError:
            return web.json_response({"error": "the body must be JSON"}, status=400)
        try:
            warm_up = service.start_warm_up(data.get("lines") if isinstance(data, dict) else None)
        except WarmUpError as err:
            return web.json_response({"error": str(err)}, status=400)
        return web.json_response(warm_up.progress())

    async def warm_up(request: web.Request) -> web.Response:
        return web.json_response(service.warm_up_progress())

    async def stop_warm_up(request: web.Request) -> web.Response:
        if service.warm_ups.current is not None:
            service.warm_ups.current.stop()
        return web.json_response(service.warm_up_progress())

    async def ask_aloud(request: web.Request) -> web.Response:
        try:
            question = VoiceQuestion.from_json(await request.json())
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        service.setup_voice.ask(question)
        return web.json_response(service.setup_voice.state())

    async def aloud(request: web.Request) -> web.Response:
        return web.json_response(service.setup_voice.state())

    async def stop_aloud(request: web.Request) -> web.Response:
        service.setup_voice.clear()
        return web.json_response(service.setup_voice.state())

    app = web.Application(client_max_size=MAX_BODY, middlewares=[authenticate])
    app.router.add_post(CONVERSATION_PATH, conversation)
    app.router.add_get(STATUS_PATH, status)
    app.router.add_post(WARM_UP_PATH, start_warm_up)
    app.router.add_get(WARM_UP_PATH, warm_up)
    app.router.add_delete(WARM_UP_PATH, stop_warm_up)
    app.router.add_post(QUESTION_PATH, ask_aloud)
    app.router.add_get(QUESTION_PATH, aloud)
    app.router.add_delete(QUESTION_PATH, stop_aloud)
    return app


async def start(service: Service, secret: str, host: str, port: int) -> web.AppRunner:
    """Start listening; `cleanup()` on the result stops it."""
    runner = web.AppRunner(make_app(service, secret), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner


def _expects(outcome: str, listen: bool) -> str:
    """What the next sentence should be: "yes_no", "answer" or "nothing"."""
    if not listen:
        return "nothing"
    return "yes_no" if outcome in ("confirm", "confirm_second_factor") else "answer"
