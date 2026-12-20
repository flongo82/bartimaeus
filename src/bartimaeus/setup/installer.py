"""The setup conversation: from nothing to a house that answers by voice.

Steps, in order; each one first looks whether it is already done, so an
interrupted setup starts again from the first step not finished:

 1. find Home Assistant (announced on the network, or the address the user writes);
 2. sign in to it ("Sign in with Home Assistant"), as an administrator;
 3. the Claude key, tried at once;
 4. the voice: the speech services Home Assistant already has, or Whisper
    and Piper on this computer (added to Home Assistant);
 5. Bartimaeus as a service of this computer;
 6. the Bartimaeus integration in Home Assistant, connected to it;
 7. the "Bartimaeus" Assist pipeline, made the preferred one;
 8. the role of each person of the house;
 9. what to fix, one thing at a time (see `fixes`): "Prefer handling
    commands locally", devices more delicate than the policy thinks, one
    name for more devices, names Assist does not recognize or that are hard
    to say;
10. the guided warm-up: a few sentences said to Assist, to learn how speech
    recognition hears the house's names and the user's yes and no.

Everything that changes something asks first, with a yes or a no; what
Bartimaeus can find out by itself it does not ask.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import anthropic

from bartimaeus import installation
from bartimaeus.config import websocket_url
from bartimaeus.ha.auth import RefreshToken, authorize_url, exchange_code
from bartimaeus.ha.catalog import Catalog
from bartimaeus.ha.client import HAAuthError, HAClient, HACommandError, HAError, TokenSource
from bartimaeus.ha.loader import load_catalog
from bartimaeus.installation import Installation
from bartimaeus.languages import (
    Language,
    UnsupportedLanguage,
    available_languages,
    get_language,
    language_code,
)
from bartimaeus.languages.prepare import LanguagePreparationError
from bartimaeus.policy import PolicyConfig, Risk, with_risks
from bartimaeus.server import DEFAULT_PORT, STATUS_PATH, WARM_UP_PATH
from bartimaeus.setup import aliases, computer, discovery, house, translate
from bartimaeus.setup.computer import Places, Services, Shell
from bartimaeus.setup.discovery import Found
from bartimaeus.setup.fixes import HouseFixes
from bartimaeus.setup.page import Conversation, Question
from bartimaeus.setup.texts import available as setup_available
from bartimaeus.setup.texts import setup_texts
from bartimaeus.setup.voice import WithVoice
from bartimaeus.speech_hints import house_hints
from bartimaeus.verify import BadName
from bartimaeus.warm_up import Line, choose_names

REPOSITORY = "https://github.com/flongo82/bartimaeus"
# The same, as HACS names it.
REPOSITORY_NAME = urlsplit(REPOSITORY).path.strip("/")
INTEGRATION = "bartimaeus"
# How long to wait for a service to answer, and for Home Assistant to come back.
VOICE_START = 900.0
SERVE_START = 60.0
# The setup's own page.
SETUP_PORT = 8766
# How many ports, from the first, are tried for Bartimaeus before giving up.
SERVE_PORTS = 10
HA_RESTART = 300.0
POLL = 3.0
# An address outside the house (TEST-NET-1): only to ask which of this
# computer's addresses leads out; nothing is sent to it.
OUTSIDE = "192.0.2.1"
# How a container calls the computer it runs on: Podman's name, then Docker's.
CONTAINER_HOST_NAMES = ("host.containers.internal", "host.docker.internal")


class Stop(Exception):
    # Not an error: the user said no, or something is missing.
    """The setup stops here; it will start again from this step."""


KeyCheck = Callable[[str, str], Awaitable[tuple[str, str] | None]]


async def check_claude_key(key: str, model: str) -> tuple[str, str] | None:
    """None if Claude accepts the key for the model; else ("rejected" or
    "unreachable", why). Free: it only asks about the model."""
    client = anthropic.AsyncAnthropic(api_key=key, max_retries=1, timeout=20)
    try:
        await client.models.retrieve(model)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as err:
        return "rejected", f"{err.status_code}"
    except anthropic.NotFoundError:
        return "rejected", f"{model}?"
    except anthropic.APIStatusError as err:
        return "unreachable", f"{err.status_code}"
    except anthropic.APIConnectionError as err:
        return "unreachable", type(err).__name__
    finally:
        await client.close()
    return None


async def serve_request(
    method: str, url: str, secret: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """A request to `bartimaeus serve`, with its secret; its JSON answer."""
    async with (
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session,
        session.request(
            method, url, json=body, headers={"Authorization": f"Bearer {secret}"}
        ) as response,
    ):
        data = await response.json(content_type=None)
        if response.status != 200 or not isinstance(data, dict):
            raise HAError(f"Bartimaeus answered {response.status} to {urlsplit(url).path}")
        return data


async def warm_up_request(
    method: str, url: str, secret: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Start (POST), follow (GET) or stop (DELETE) the warm-up on `bartimaeus serve`."""
    try:
        return await serve_request(method, f"{url.rstrip('/')}{WARM_UP_PATH}", secret, body)
    except HAError as err:
        raise HAError(str(err).replace(WARM_UP_PATH, "the warm-up")) from None


async def bartimaeus_answers(url: str, secret: str) -> bool:
    """Whether `bartimaeus serve` answers at this address, with this secret."""
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session,
            session.get(
                f"{url.rstrip('/')}{STATUS_PATH}", headers={"Authorization": f"Bearer {secret}"}
            ) as response,
        ):
            if response.status != 200:
                return False
            data = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return False
    return isinstance(data, dict) and data.get("name") == "bartimaeus"


@dataclass
class Tools:
    """What the setup uses outside itself: the tests replace it."""

    shell: Shell
    places: Places
    find_houses: Callable[[], Awaitable[list[Found]]] = discovery.find
    is_home_assistant: Callable[[str], Awaitable[bool]] = discovery.is_home_assistant
    wyoming_answers: Callable[[str, int], Awaitable[bool]] = computer.wyoming_answers
    port_open: Callable[[str, int], Awaitable[bool]] = computer.port_open
    podman: Callable[[], computer.Podman] = computer.podman
    gpu: Callable[[], computer.Gpu] = computer.gpu
    is_this_computer: Callable[[str], bool] = computer.is_this_computer
    address_towards: Callable[[str], str] = computer.address_towards
    copy_integration: Callable[[Path], None] = computer.copy_integration
    integration_differs: Callable[[Path], bool] = computer.integration_differs
    integration_version: Callable[[], str] = computer.integration_version
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    check_key: KeyCheck = check_claude_key
    serve_answers: Callable[[str, str], Awaitable[bool]] = bartimaeus_answers
    warm_up: Callable[..., Awaitable[dict[str, Any]]] = warm_up_request
    propose_aliases: Callable[..., Awaitable[dict[str, str]]] = aliases.propose
    prepare_words: Callable[[str, str, str], Awaitable[None]] = translate.prepare_words
    ask_aloud: Callable[..., Awaitable[dict[str, Any]]] = serve_request


# The answer to "change anyone's role?" that changes nobody's: not a user ID.
KEEP_ROLES = "-"


class Installer:
    def __init__(
        self,
        conversation: Conversation,
        tools: Tools,
        *,
        config_dir: Path,
        page_origin: str,
        model: str,
        policy: PolicyConfig,
        serve_port: int = DEFAULT_PORT,
    ) -> None:
        self.talk = conversation
        self.tools = tools
        self.config_dir = config_dir
        self.page_origin = page_origin.rstrip("/")
        self.model = model
        self.policy = policy
        self.serve_port = serve_port
        self.saved = Installation()
        self.client: HAClient | None = None
        self.token: TokenSource | None = None
        self.house: dict[str, Any] = {}
        self.engines: house.Engines | None = None
        # True once Home Assistant has Bartimaeus's voice pipeline, preferred.
        self.voice_pipeline = False

    @property
    def t(self) -> Callable[..., str]:
        return self.talk.texts

    async def run(self) -> bool:
        """The whole conversation; True if the setup reached its end."""
        self.saved = installation.load(self.config_dir)
        self.talk.say(self.t("welcome"))
        try:
            await self._find_home_assistant()
            await self._sign_in()
            await self._claude_key()
            await self._words()
            await self._voice()
            await self._serve()
            await self._integration()
            await self._pipeline()
            self._voice_questions()
            await self._roles()
            await self._fixes()
            await self._warm_up()
        except Stop:
            self.talk.say(self.t("stopped"))
            return False
        except (HAError, OSError, aiohttp.ClientError) as err:
            self.talk.say(self.t("failed", reason=str(err) or type(err).__name__))
            return False
        finally:
            if isinstance(self.talk, WithVoice):
                await self.talk.stop()
            if self.client is not None:
                await self.client.close()
        self.talk.say(self.t("finished"))
        return True

    def _save(self, **changes: Any) -> None:
        self.saved = replace(self.saved, **changes)
        installation.save(self.config_dir, self.saved)

    async def _yes(self, text: str) -> bool:
        return await self.talk.ask(Question("yes_no", text)) == "yes"

    # --- 1. Home Assistant ------------------------------------------------------------

    async def _find_home_assistant(self) -> None:
        url = self.saved.ha_url
        if url and await self.tools.is_home_assistant(url):
            self.talk.say(self.t("ha_again", url=url))
            return
        url = await self._choose_house(await self.tools.find_houses())
        while url is None:
            written = await self.talk.ask(Question("text", self.t("ha_ask_address")))
            candidate = discovery.normalize(written)
            if candidate and await self.tools.is_home_assistant(candidate):
                url = candidate
            else:
                self.talk.say(self.t("ha_no_answer", url=candidate or written))
        if url != self.saved.ha_url:
            # Another house: the sign-in and the roles were the other one's.
            self._save(ha_url=url, ha_client_id=None, ha_refresh_token=None, roles={})

    async def _choose_house(self, found: list[Found]) -> str | None:
        if len(found) == 1:
            item = found[0]
            question = (
                self.t("ha_found_one", name=item.name, url=item.url)
                if item.name
                else self.t("ha_found_address", url=item.url)
            )
            return item.url if await self._yes(question) else None
        if len(found) > 1:
            options = tuple(
                (item.url, f"{item.name} ({item.url})" if item.name else item.url) for item in found
            )
            choice = await self.talk.ask(
                Question(
                    "choice",
                    self.t("ha_found_many"),
                    options=(*options, ("", self.t("ha_none_of_these"))),
                )
            )
            return choice or None
        return None

    # --- 2. Signing in ------------------------------------------------------------------

    async def _sign_in(self) -> None:
        url = self.saved.ha_url
        assert url is not None
        if self.saved.signed_in:
            source = RefreshToken(
                url, self.saved.ha_client_id or "", self.saved.ha_refresh_token or ""
            )
            try:
                user = await self._connect(source)
            except HAAuthError:
                user = None
            if user is not None and user.get("is_admin"):
                self.talk.say(self.t("sign_in_again", user=user.get("name", "?")))
                await self._read_house()
                return
        client_id = f"{self.page_origin}/"
        while True:
            state = secrets.token_urlsafe(24)
            code = await self.talk.ask(
                Question(
                    "link",
                    self.t("sign_in"),
                    url=authorize_url(url, client_id, f"{self.page_origin}/auth/callback", state),
                    state=state,
                    button=self.t("sign_in_button"),
                )
            )
            try:
                tokens = await exchange_code(url, client_id, code)
                source = RefreshToken(url, client_id, tokens.refresh_token)
                source.remember(tokens.access_token, tokens.expires_in)
                user = await self._connect(source)
            except HAAuthError as err:
                self.talk.say(self.t("sign_in_failed", reason=str(err)))
                continue
            if not user.get("is_admin"):
                self.talk.say(self.t("sign_in_not_admin", user=user.get("name", "?")))
                continue
            self._save(ha_client_id=client_id, ha_refresh_token=tokens.refresh_token)
            self.talk.say(self.t("sign_in_ok", user=user.get("name", "?")))
            await self._read_house()
            return

    async def _connect(self, source: TokenSource) -> dict[str, Any]:
        assert self.saved.ha_url is not None
        if self.client is not None:
            await self.client.close()
        self.client = HAClient(websocket_url(self.saved.ha_url), source)
        self.token = source
        await self.client.connect()
        return await house.current_user(self.client)

    async def _read_house(self) -> None:
        assert self.client is not None
        self.house = await house.house_config(self.client)
        if getattr(self.talk, "browser_language", None) is None:
            # Nothing better known: the house's language, if the setup speaks it.
            self.talk.texts = setup_texts(self.house.get("language"))

    @property
    def language(self) -> str:
        return str(self.house.get("language") or self.talk.texts.code)

    @property
    def ha_host(self) -> str:
        return urlsplit(self.saved.ha_url or "").hostname or ""

    def _on_this_computer(self) -> bool:
        return self.tools.is_this_computer(self.ha_host)

    def _listen_address(self) -> str:
        """Where this computer's services listen for Home Assistant."""
        if not self._on_this_computer():
            return self.tools.address_towards(self.ha_host)
        if self.saved.ha_reaches is not None:
            # Home Assistant in a container with a network of its own.
            return self.tools.address_towards(OUTSIDE)
        return "127.0.0.1"

    def _reach_address(self) -> str:
        """The address Home Assistant reaches this computer's services at."""
        return self.saved.ha_reaches or self._listen_address()

    async def _add_reachable(
        self,
        handler: str,
        answer: Callable[[str], dict[str, Any]],
        rebind: Callable[[str], Awaitable[bool]],
    ) -> tuple[house.FlowResult, str | None]:
        """Set up an integration whose form wants this computer's address, with an
        address Home Assistant reaches: the result, and that address.

        Home Assistant on this computer, in a container with a network of its
        own, does not reach 127.0.0.1: there it is the container itself. Then
        this computer's services listen on its network address instead
        (`rebind`), and Home Assistant gets the names containers have for the
        computer they run on, then that address.
        """
        url = self.saved.ha_url or ""
        hosts = [self._reach_address()]
        result = await house.add_entry(url, self._token(), handler, [answer(h) for h in hosts])
        lan = self.tools.address_towards(OUTSIDE)
        if (
            not result.cannot_connect
            or not self._on_this_computer()
            or self.saved.ha_reaches is not None
            or lan.startswith("127.")
        ):
            return result, hosts[0] if result.created else None
        self.talk.say(self.t("ha_in_container", address=lan))
        if not await rebind(lan):
            return result, None
        hosts = [*CONTAINER_HOST_NAMES, lan]
        result = await house.add_entry(url, self._token(), handler, [answer(h) for h in hosts])
        if not result.created or result.used is None:
            await rebind("127.0.0.1")  # as it was
            return result, None
        self._save(ha_reaches=hosts[result.used])
        return result, hosts[result.used]

    def _cannot_reach(self, result: house.FlowResult, what: str, host: str, port: int) -> bool:
        """Say that Home Assistant does not reach a service; False if that was not the problem."""
        if result.cannot_connect:
            self.talk.say(self.t("ha_cannot_reach", what=what, address=f"{host}:{port}", port=port))
        return result.cannot_connect

    # --- 3. Claude ----------------------------------------------------------------------

    async def _claude_key(self) -> None:
        key = self.saved.claude_key
        if key and await self.tools.check_key(key, self.model) is None:
            self.talk.say(self.t("key_again"))
            return
        while True:
            key = await self.talk.ask(Question("secret", self.t("key_ask")))
            problem = await self.tools.check_key(key, self.model)
            if problem is None:
                self._save(claude_key=key)
                self.talk.say(self.t("key_ok"))
                return
            kind, reason = problem
            self.talk.say(self.t(f"key_{kind}", reason=reason))

    async def _words(self) -> None:
        """A house language Bartimaeus does not speak yet: its words and the
        setup's sentences, prepared once with Claude now that there is a key."""
        code = language_code(self.language)
        if code in available_languages() and code in setup_available():
            return
        self.talk.say(self.t("words_preparing", language=code))
        try:
            await self.tools.prepare_words(self.saved.claude_key or "", self.model, code)
        except LanguagePreparationError as err:
            self.talk.say(self.t("words_failed", reason=str(err)))
            return
        if getattr(self.talk, "browser_language", None) is None:
            self.talk.texts = setup_texts(code)
        self.talk.say(self.t("words_ready"))

    # --- 4. The voice -------------------------------------------------------------------

    async def _voice(self) -> None:
        assert self.client is not None
        found = await house.engines(self.client, self.language)
        if found.stt and found.tts:
            names = await self._names([found.stt, found.tts])
            if await self._yes(self.t("voice_in_ha", stt=names[0], tts=names[1])):
                self.engines = found
                await self._speech_hints()
                return
        listen = self._listen_address()
        here = await self.tools.wyoming_answers(
            listen, computer.WHISPER_PORT
        ) and await self.tools.wyoming_answers(listen, computer.PIPER_PORT)
        # The setup's own, from an earlier run, are used without asking.
        use_here = here and (self._voice_is_ours() or await self._yes(self.t("voice_here")))
        if not use_here:
            if blocked := await self._voice_blocked(listen):
                self.talk.say(blocked)
                self.talk.say(self.t("voice_skipped"))
                return
            if not await self._voice_services(listen):
                self.talk.say(self.t("voice_skipped"))
                return
        for what, port in (("Whisper", computer.WHISPER_PORT), ("Piper", computer.PIPER_PORT)):
            result, _ = await self._add_reachable(
                "wyoming", lambda host, port=port: {"host": host, "port": port}, self._rebind_voice
            )
            if result.created:
                self.talk.say(self.t("voice_added", name=result.title or "Wyoming"))
            elif self._cannot_reach(result, what, self._reach_address(), port):
                raise Stop
        self.engines = await house.engines(self.client, self.language)
        await self._speech_hints()

    def _voice_is_ours(self) -> bool:
        quadlet = self.tools.places.quadlet
        return all(
            computer.is_setup_unit(quadlet / f"{unit}.container")
            for unit in (computer.WHISPER, computer.PIPER)
        )

    async def _voice_blocked(self, listen: str) -> str | None:
        """Why the setup cannot make its Whisper and Piper here, if it cannot: what
        it would need is someone else's. Nothing of theirs is touched."""
        quadlet = self.tools.places.quadlet
        for unit, port in (
            (computer.WHISPER, computer.WHISPER_PORT),
            (computer.PIPER, computer.PIPER_PORT),
        ):
            path = quadlet / f"{unit}.container"
            if computer.not_ours(path):
                return self.t("voice_not_ours", path=str(path))
            if not computer.is_setup_unit(path) and await self.tools.port_open(listen, port):
                return self.t("voice_port_busy", port=port, address=listen)
        return None

    async def _rebind_voice(self, listen: str) -> bool:
        """The setup's Whisper and Piper, listening at `listen` from now on;
        False if they are not the setup's."""
        places = self.tools.places
        units = ((computer.WHISPER, computer.WHISPER_PORT), (computer.PIPER, computer.PIPER_PORT))
        if not all(computer.is_setup_unit(places.quadlet / f"{u}.container") for u, _ in units):
            return False
        services = Services(self.tools.shell, places)
        for unit, port in units:
            computer.listen_on(places.quadlet / f"{unit}.container", listen)
            if await services.start(f"{unit}.service") is not None or not await self._wait(
                lambda port=port: self.tools.wyoming_answers(listen, port), VOICE_START
            ):
                return False
        return True

    async def _speech_hints(self) -> None:
        """The house's names for the setup's Whisper, if it is the one in use here."""
        places = self.tools.places
        if not computer.takes_prompt(places):
            return
        hints = await self._house_hints()
        if computer.write_prompt(places, hints):
            self.talk.say(self.t("voice_hints_updated"))
            services = Services(self.tools.shell, places)
            if problem := await services.start(f"{computer.WHISPER}.service"):
                self._failed("Whisper", problem)
            listen = self._listen_address()
            if not await self._wait(
                lambda: self.tools.wyoming_answers(listen, computer.WHISPER_PORT), VOICE_START
            ):
                self._failed("Whisper", "no answer")
        if hints != self.saved.speech_hints:
            self._save(speech_hints=hints)

    async def _house_hints(self) -> str:
        assert self.client is not None
        catalog = await load_catalog(self.client, "assist")
        spoken = setup_texts(self.language)
        answers: list[str] = []
        if spoken.code == language_code(self.language):
            answers = [spoken("warm_up_yes"), spoken("warm_up_no"), spoken("warm_up_cancel")]
        return house_hints(catalog, answers)

    async def _voice_services(self, listen: str) -> bool:
        """Whisper and Piper on this computer; False if the user prefers without voice."""
        match self.tools.podman():
            case "missing":
                self.talk.say(self.t("podman_missing"))
                raise Stop
            case "old":
                self.talk.say(self.t("quadlet_missing"))
                raise Stop
        card = self.tools.gpu()
        if card == "ok":
            self.talk.say(self.t("gpu_ok"))
        elif not await self._yes(self.t(f"gpu_{card}")):
            raise Stop
        size = computer.DOWNLOAD_GPU if card == "ok" else computer.DOWNLOAD_CPU
        if not await self._yes(self.t("voice_create", size=size)):
            return False
        services = Services(self.tools.shell, self.tools.places)
        for what, image in (("Whisper", computer.WHISPER_IMAGE), ("Piper", computer.PIPER_IMAGE)):
            self.talk.say(self.t("voice_downloading", what=what))
            if problem := await services.pull(image):
                self._failed(what, problem)
        if card == "ok":
            self.talk.say(self.t("voice_downloading", what="cuBLAS, cuDNN"))
            if problem := await services.cuda_libraries():
                self._failed("Whisper", problem)
        places = self.tools.places
        for folder in (places.data / "whisper", places.data / "piper"):
            folder.mkdir(parents=True, exist_ok=True)
        code = language_code(self.language)
        if card == "ok":
            # Before its first start: Whisper does not start without the file.
            computer.write_prompt(places, await self._house_hints())
        services.write_unit(
            places.quadlet,
            f"{computer.WHISPER}.container",
            computer.whisper_unit(places, listen=listen, language=code, card=card == "ok"),
        )
        voice = await self._piper_voice()
        if voice is None:
            self._failed("Piper", f"no voice for {self.language}")
        services.write_unit(
            places.quadlet,
            f"{computer.PIPER}.container",
            computer.piper_unit(places, listen=listen, voice=voice),
        )
        for what, unit, port in (
            ("Whisper", computer.WHISPER, computer.WHISPER_PORT),
            ("Piper", computer.PIPER, computer.PIPER_PORT),
        ):
            self.talk.say(self.t("voice_starting", what=what))
            if problem := await services.start(f"{unit}.service"):
                self._failed(what, problem)
            if not await self._wait(
                lambda port=port: self.tools.wyoming_answers(listen, port), VOICE_START
            ):
                self._failed(what, "no answer")
        self.talk.say(self.t("voice_ready"))
        return True

    async def _piper_voice(self) -> str | None:
        """The voice of the house's language: the one its texts name, else
        one from Piper's own list."""
        spoken = setup_texts(self.language)
        if spoken.code == language_code(self.language) and spoken.piper_voice:
            return spoken.piper_voice
        return await computer.piper_voice(self.tools.shell, self.language)

    def _failed(self, what: str, reason: str) -> None:
        self.talk.say(self.t("voice_failed", what=what, reason=reason))
        raise Stop

    async def _wait(self, ready: Callable[[], Awaitable[bool]], seconds: float) -> bool:
        waited = 0.0
        while not await ready():
            if waited >= seconds:
                return False
            await self.tools.sleep(POLL)
            waited += POLL
        return True

    async def _names(self, entity_ids: list[str]) -> list[str]:
        assert self.client is not None
        states = {s["entity_id"]: s for s in await self.client.command("get_states")}
        return [
            str((states.get(e) or {}).get("attributes", {}).get("friendly_name") or e)
            for e in entity_ids
        ]

    def _token(self) -> TokenSource:
        assert self.token is not None
        return self.token

    # --- 5. Bartimaeus as a service -----------------------------------------------------------

    async def _serve(self) -> None:
        listen = self._listen_address()
        if self.saved.secret is None:
            # A new secret: whatever the integration was told before is no longer valid.
            self._save(secret=secrets.token_urlsafe(32), integration_address=None)
        secret = self.saved.secret
        assert secret is not None
        unit = self.tools.places.systemd / f"{computer.SERVE}.service"
        if computer.not_ours(unit):
            self.talk.say(self.t("serve_not_ours", path=str(unit)))
            raise Stop
        port, answers = await self._serve_port(listen, secret)
        if (listen, port) != (self.saved.serve_host, self.saved.serve_port):
            self._save(serve_host=listen, serve_port=port)
        address = f"http://{listen}:{port}"
        if answers:
            self.talk.say(self.t("serve_ready", address=address))
            return
        if not await self._yes(self.t("serve_ask")):
            raise Stop
        services = Services(self.tools.shell, self.tools.places)
        services.write_unit(
            self.tools.places.systemd,
            f"{computer.SERVE}.service",
            computer.serve_unit(listen=listen, port=port),
        )
        problem = await services.start(f"{computer.SERVE}.service", enable=True)
        if problem is None and not await self._wait(
            lambda: self.tools.serve_answers(address, secret), SERVE_START
        ):
            problem = "no answer"
        if problem is not None:
            self.talk.say(self.t("serve_failed", reason=problem))
            raise Stop
        self.talk.say(self.t("serve_ready", address=address))
        if not await services.lingering() and await self._yes(self.t("serve_linger")):
            await services.linger()

    # --- 6. The integration ---------------------------------------------------------------

    async def _integration(self) -> None:
        assert self.client is not None
        if not await house.has_integration(self.client, INTEGRATION):
            await self._install_integration()
        else:
            await self._update_integration()
        port = self.saved.serve_port
        address = f"http://{self._reach_address()}:{port}"
        for entry in await house.entries(self.client, INTEGRATION):
            if entry.get("state") == "loaded" and self.saved.integration_address == address:
                self.talk.say(self.t("integration_ready"))
                return
            # Set up by hand, or for another address or secret: set up again, if the user agrees.
            if not await self._yes(self.t("integration_other")):
                raise Stop
            await self.client.command("config_entries/delete", entry_id=entry["entry_id"])
        result, host = await self._add_reachable(
            INTEGRATION,
            lambda host: {"url": f"http://{host}:{port}", "secret": self.saved.secret},
            self._rebind_serve,
        )
        if not result.created or host is None:
            if not self._cannot_reach(result, "Bartimaeus", self._reach_address(), port or 0):
                reason = (result.errors or {}).get("base") or result.reason or result.type
                self.talk.say(self.t("integration_failed", reason=reason))
            raise Stop
        self._save(integration_address=f"http://{host}:{port}")
        self.talk.say(self.t("integration_ready"))

    async def _serve_port(self, listen: str, secret: str) -> tuple[int, bool]:
        """The port for Bartimaeus, and whether it already answers there.

        The one chosen before, or the one asked for; if another program has it,
        the next free one, and the user is told.
        """
        first = self.saved.serve_port if self.serve_port == DEFAULT_PORT else None
        first = first or self.serve_port
        ours = computer.is_setup_unit(self.tools.places.systemd / f"{computer.SERVE}.service")
        for port in range(first, first + SERVE_PORTS):
            if port == SETUP_PORT:
                continue
            if await self.tools.serve_answers(f"http://{listen}:{port}", secret):
                return port, True
            if (ours and port == self.saved.serve_port) or not await self.tools.port_open(
                listen, port
            ):
                break
        else:
            self.talk.say(self.t("serve_port_busy", port=first, address=listen))
            raise Stop
        if port != first:
            self.talk.say(self.t("serve_port_moved", port=first, other=port))
        return port, False

    async def _rebind_serve(self, listen: str) -> bool:
        """`bartimaeus serve`, listening at `listen` from now on; False if the
        setup did not install it."""
        systemd = self.tools.places.systemd
        if not computer.is_setup_unit(systemd / f"{computer.SERVE}.service"):
            return False
        port = self.saved.serve_port or self.serve_port
        services = Services(self.tools.shell, self.tools.places)
        services.write_unit(
            systemd, f"{computer.SERVE}.service", computer.serve_unit(listen=listen, port=port)
        )
        secret = self.saved.secret or ""
        address = f"http://{listen}:{port}"
        if await services.start(f"{computer.SERVE}.service") is not None or not await self._wait(
            lambda: self.tools.serve_answers(address, secret), SERVE_START
        ):
            return False
        self._save(serve_host=listen)
        return True

    async def _local_folder(self) -> Path | None:
        """Home Assistant's configuration folder, if it is on this computer and writable."""
        if not self.tools.is_this_computer(self.ha_host):
            return None
        return await computer.ha_folder(
            self.tools.shell, str(self.house.get("config_dir") or ""), self.house
        )

    async def _install_integration(self) -> None:
        assert self.client is not None
        folder = await self._local_folder()
        if folder is not None:
            if not await self._yes(self.t("integration_copy")):
                raise Stop
            self.tools.copy_integration(folder)
            await self._restart_home_assistant()
        if folder is not None:
            if not await house.has_integration(self.client, INTEGRATION):
                self.talk.say(self.t("integration_still_missing"))
                raise Stop
            return
        await self._integration_from_user()

    async def _integration_from_user(self) -> None:
        """Home Assistant on another computer. With HACS there, the setup can add
        Bartimaeus to it and download it, after a yes; otherwise the files come from
        the user, with HACS or by hand. Then Home Assistant restarts to load them."""
        assert self.client is not None
        offer_hacs = True
        while not await house.has_integration(self.client, INTEGRATION):
            listed = await house.hacs_repositories(self.client)
            entry = house.hacs_repository(listed or [], REPOSITORY_NAME)
            if listed is not None and offer_hacs and not (entry and entry.installed):
                offer_hacs = False
                if await self._yes(self.t("integration_hacs_add", repo=REPOSITORY)):
                    entry = await self._hacs_bring(entry)
            if not (entry and entry.installed):
                key = "integration_hacs" if listed is not None else "integration_by_hand"
                await self.talk.ask(
                    Question(
                        "ok", self.t(key, repo=REPOSITORY), button=self.t("integration_hacs_done")
                    )
                )
                listed = await house.hacs_repositories(self.client)
                entry = house.hacs_repository(listed or [], REPOSITORY_NAME)
                if listed is not None and not (entry and entry.installed):
                    self.talk.say(self.t("integration_hacs_missing"))
                    continue
            if not await self._yes(self.t("integration_load")):
                raise Stop
            await self._restart_home_assistant()
            if await house.has_integration(self.client, INTEGRATION):
                return
            self.talk.say(self.t("integration_still_missing"))
            if entry and entry.installed:
                # HACS has the files and Home Assistant does not load them:
                # its log says why, and asking again would not help.
                raise Stop

    async def _hacs_bring(self, entry: house.HacsRepository | None) -> house.HacsRepository | None:
        """Bartimaeus added to HACS's list, if it is not there, and downloaded; None if
        HACS did not take it."""
        assert self.client is not None
        self.talk.say(self.t("integration_hacs_adding"))
        if entry is None:
            with contextlib.suppress(HACommandError):
                await house.hacs_add(self.client, REPOSITORY)
            listed = await house.hacs_repositories(self.client)
            entry = house.hacs_repository(listed or [], REPOSITORY_NAME)
            if entry is None:
                self.talk.say(self.t("integration_hacs_add_failed"))
                return None
        if not await self._hacs_download(entry):
            return None
        return house.hacs_repository(
            await house.hacs_repositories(self.client) or [], REPOSITORY_NAME
        )

    async def _hacs_download(self, entry: house.HacsRepository) -> bool:
        assert self.client is not None
        try:
            await house.hacs_download(self.client, entry.id)
        except HACommandError as err:
            self.talk.say(self.t("integration_hacs_download_failed", reason=err.message))
            return False
        return True

    async def _update_integration(self) -> None:
        """An integration in Home Assistant older than this Bartimaeus: brought up to
        date after a yes, the way it came: by HACS, copied here, or by the user."""
        assert self.client is not None
        entry = house.hacs_repository(
            await house.hacs_repositories(self.client) or [], REPOSITORY_NAME
        )
        if entry is not None and entry.installed:
            # HACS's own files: a copy over them would leave HACS believing the wrong version.
            if not entry.pending_upgrade or not await self._yes(self.t("integration_update_hacs")):
                return
            if await self._hacs_download(entry):
                await self._restart_home_assistant()
                self.talk.say(self.t("integration_updated"))
            return
        folder = await self._local_folder()
        if folder is not None:
            if not self.tools.integration_differs(folder) or not await self._yes(
                self.t("integration_update_copy")
            ):
                return
            self.tools.copy_integration(folder)
            await self._restart_home_assistant()
            self.talk.say(self.t("integration_updated"))
            return
        old = await house.integration_version(self.client, INTEGRATION)
        new = self.tools.integration_version()
        if old is None or old == new:
            return
        await self.talk.ask(
            Question(
                "ok",
                self.t("integration_update_by_hand", old=old, new=new, repo=REPOSITORY),
                button=self.t("integration_hacs_done"),
            )
        )
        if not await self._yes(self.t("integration_load")):
            return
        await self._restart_home_assistant()
        if await house.integration_version(self.client, INTEGRATION) == new:
            self.talk.say(self.t("integration_updated"))
        else:
            self.talk.say(self.t("integration_still_old", old=old))

    async def _restart_home_assistant(self) -> None:
        assert self.client is not None
        self.talk.say(self.t("integration_restarting"))
        await house.restart(self.client)
        await self.tools.sleep(POLL * 3)
        url = self.saved.ha_url or ""

        async def back() -> bool:
            assert self.client is not None
            if not await self.tools.is_home_assistant(url):
                return False
            try:
                await self.client.reconnect()
            except HAError:
                return False
            return True

        if not await self._wait(back, HA_RESTART):
            raise HAError(f"Home Assistant did not come back at {url}")
        self.talk.say(self.t("integration_back"))

    # --- 7. The pipeline ------------------------------------------------------------------

    async def _pipeline(self) -> None:
        assert self.client is not None
        agent = await house.agent_entity(self.client)
        if agent is None:
            raise HAError("the Bartimaeus integration made no conversation agent")
        found, preferred = await house.pipelines(self.client)
        ours = next((p for p in found if p.get("name") == house.PIPELINE_NAME), None)
        if (
            ours is not None
            and ours.get("conversation_engine") == agent
            and preferred == ours["id"]
        ):
            self.talk.say(self.t("pipeline_again"))
            self.voice_pipeline = self._has_voice()
            return
        if not await self._yes(self.t("pipeline_ask")):
            return
        engines = self.engines or house.Engines(None, None, None, None)
        voice = None
        if engines.tts and engines.tts_language:
            voice = await house.voice(
                self.client,
                engines.tts,
                engines.tts_language,
                setup_texts(self.language).piper_voice,
            )
        pipeline_id = await house.save_pipeline(
            self.client,
            {
                "name": house.PIPELINE_NAME,
                "conversation_engine": agent,
                "conversation_language": self.language,
                "language": self.language,
                "stt_engine": engines.stt,
                "stt_language": engines.stt_language,
                "tts_engine": engines.tts,
                "tts_language": engines.tts_language,
                "tts_voice": voice,
                "wake_word_entity": None,
                "wake_word_id": None,
                # Bartimaeus has its own fast lane, with its policy and confirmations.
                "prefer_local_intents": False,
            },
            existing=ours["id"] if ours is not None else None,
        )
        await house.set_preferred(self.client, pipeline_id)
        self.talk.say(self.t("pipeline_ready"))
        self.voice_pipeline = self._has_voice()

    def _has_voice(self) -> bool:
        return bool(self.engines and self.engines.stt and self.engines.tts)

    def _voice_questions(self) -> None:
        """From here on, the questions answered aloud are asked aloud too."""
        if not self.voice_pipeline or isinstance(self.talk, WithVoice):
            return
        if self.talk.texts.code != language_code(self.language):
            # The voice speaks the house's language, and the page another one.
            return
        self.talk = WithVoice(
            self.talk,
            self.tools.ask_aloud,
            f"http://{self.saved.serve_host}:{self.saved.serve_port}",
            self.saved.secret or "",
            sleep=self.tools.sleep,
        )
        self.talk.say(self.t("voice_questions"))

    # --- 8. Roles ---------------------------------------------------------------------------

    async def _roles(self) -> None:
        assert self.client is not None
        everyone = await house.people(self.client)
        known = [p for p in everyone if p.user_id in self.saved.roles]
        people = [p for p in everyone if p.user_id not in self.saved.roles]
        if people:
            await self._new_roles(people)
        await self._change_roles(known)

    async def _new_roles(self, people: list[house.Person]) -> None:
        self.talk.say(self.t("roles_intro"))
        roles = dict(self.saved.roles)
        top = self._top_role()
        for person in people:
            role = None
            if person.admin and await self._yes(
                self.t(
                    "role_admin",
                    name=person.name,
                    role=self._role_label(top),
                    meaning=self._role_meaning(top),
                )
            ):
                role = top
            if role is None:
                role = await self.talk.ask(
                    Question(
                        "choice",
                        self.t("role_choose", name=person.name),
                        options=self._role_options(),
                    )
                )
            roles[person.user_id] = role
            self._save(roles=roles)
        self.talk.say(self.t("roles_saved"))

    async def _change_roles(self, people: list[house.Person]) -> None:
        """The roles given in an earlier run, changed one at a time if the user wants."""
        while people:
            options = [(KEEP_ROLES, self.t("roles_change_none"))]
            for person in people:
                role = self._role_label(self.saved.roles[person.user_id])
                label = self.t("roles_change_person", name=person.name, role=role)
                options.append((person.user_id, label))
            chosen = await self.talk.ask(
                Question("choice", self.t("roles_change"), options=tuple(options))
            )
            person = next((p for p in people if p.user_id == chosen), None)
            if person is None:
                return
            role = await self.talk.ask(
                Question(
                    "choice",
                    self.t("role_choose", name=person.name),
                    options=self._role_options(),
                )
            )
            self._save(roles={**self.saved.roles, person.user_id: role})
            self.talk.say(self.t("role_changed", name=person.name, role=self._role_label(role)))

    def _role_options(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (name, f"{self._role_label(name)}: {self._role_meaning(name)}")
            for name in self._roles_by_power()
        )

    def _roles_by_power(self) -> list[str]:
        return sorted(self.policy.roles, key=lambda n: -int(self.policy.roles[n].max_risk))

    def _top_role(self) -> str:
        return self._roles_by_power()[0]

    def _role_label(self, role: str) -> str:
        try:
            return self.t(f"role_{role}")
        except KeyError:
            return role

    def _role_meaning(self, role: str) -> str:
        try:
            return self.t(f"role_{role}_meaning")
        except KeyError:
            return role

    # --- 9. Fixes ---------------------------------------------------------------------------

    async def _fixes(self) -> None:
        assert self.client is not None
        try:
            language: Language | None = get_language(self.language)
        except UnsupportedLanguage:
            language = None  # only the checks that need no words of the language
        fixes = HouseFixes(
            self.talk,
            self.client,
            catalog=await load_catalog(self.client, "assist"),
            policy=with_risks(self.policy, self.saved.risks),
            language=language,
            declined=self.saved.declined,
            decline=self._decline,
            set_risk=self._set_risk,
            propose=self._propose_aliases,
        )
        await fixes.run()

    def _decline(self, key: str) -> None:
        if key not in self.saved.declined:
            self._save(declined=(*self.saved.declined, key))

    def _set_risk(self, entity_id: str, risk: Risk) -> None:
        self._save(risks={**self.saved.risks, entity_id: risk.label})

    async def _propose_aliases(
        self, items: list[BadName], catalog: Catalog, language: Language
    ) -> dict[str, str]:
        return await self.tools.propose_aliases(
            self.saved.claude_key or "", self.model, items, catalog, language
        )

    # --- 10. The warm-up ------------------------------------------------------------------

    async def _warm_up(self) -> None:
        assert self.client is not None
        if self.saved.warm_up_done or self.engines is None or self.engines.stt is None:
            return
        if not await self._yes(self.t("warm_up_ask")):
            self._save(warm_up_done=True)
            return
        catalog = await load_catalog(self.client, "assist")
        lines = [Line(name, "name") for name in choose_names(catalog)]
        spoken = setup_texts(self.language)
        if spoken.code == language_code(self.language):
            # The yes and no to say, in the house's language, whatever the page's.
            lines += [
                Line(spoken("warm_up_yes"), "yes"),
                Line(spoken("warm_up_no"), "no"),
                Line(spoken("warm_up_cancel"), "no"),
            ]
        if not lines:
            return
        try:
            learned = await self._warm_up_with(lines)
        except (HAError, aiohttp.ClientError, TimeoutError, KeyError, TypeError) as err:
            # Everything else is ready: the warm-up is not worth failing the setup for.
            self.talk.say(self.t("warm_up_failed", problem=str(err) or type(err).__name__))
            return
        if learned is None:
            self.talk.say(self.t("warm_up_nothing"))
            return
        if learned == 0:
            self.talk.say(self.t("warm_up_all_right"))
        elif learned == 1:
            self.talk.say(self.t("warm_up_over_one"))
        else:
            self.talk.say(self.t("warm_up_over", count=learned))
        self._save(warm_up_done=True)

    async def _warm_up_with(self, lines: list[Line]) -> int | None:
        """The warm-up on `serve`: how many corrections it learned, None if it heard nothing."""
        address = f"http://{self.saved.serve_host}:{self.saved.serve_port}"
        secret = self.saved.secret or ""
        body = {"lines": [{"say": line.say, "kind": line.kind} for line in lines]}
        progress = await self.tools.warm_up("POST", address, secret, body)
        said = ", ".join(self.t("warm_up_line", say=line.say) for line in lines)
        self.talk.say(self.t("warm_up_start", lines=said))
        stop = asyncio.create_task(
            self.talk.ask(Question("ok", self.t("warm_up_button"), button=self.t("warm_up_button")))
        )
        shown = 0
        learned = 0
        try:
            while True:
                for heard in progress["heard"][shown:]:
                    self.talk.say(self.t("warm_up_heard", say=heard["say"], heard=heard["heard"]))
                    for said, meant in heard["learned"]:
                        self.talk.say(self.t("warm_up_learned", heard=said, meant=meant))
                        learned += 1
                shown = len(progress["heard"])
                if not progress["active"] or stop.done():
                    break
                await self.tools.sleep(1.0)
                progress = await self.tools.warm_up("GET", address, secret)
        finally:
            if not stop.done():
                stop.cancel()
            await asyncio.gather(stop, return_exceptions=True)
        if progress["active"]:
            await self.tools.warm_up("DELETE", address, secret)
        return learned if shown else None
