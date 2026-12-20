"""The whole setup conversation, against a fake Home Assistant and a fake computer."""

import asyncio
import hashlib
import inspect
import json
import socket
from collections.abc import Callable, Iterator, Sequence
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest

from bartimaeus import installation
from bartimaeus.config import Settings
from bartimaeus.ha.client import HAError
from bartimaeus.languages import prepared_folder, use_folder
from bartimaeus.languages.prepare import LanguagePreparationError
from bartimaeus.policy import load_policy
from bartimaeus.setup import discovery, run
from bartimaeus.setup.computer import (
    Places,
    Services,
    UnitNotOurs,
    copy_integration,
    integration_differs,
    integration_version,
    piper_unit,
    serve_unit,
    whisper_unit,
)
from bartimaeus.setup.discovery import Found
from bartimaeus.setup.installer import KEEP_ROLES, Installer, Stop, Tools
from bartimaeus.setup.page import Question
from bartimaeus.setup.texts import setup_texts
from tests.fake_ha import FakeHomeAssistant

ORIGIN = "http://127.0.0.1:8766"
CLIENT_ID = f"{ORIGIN}/"
Answer = str | Callable[[Question], Any]


class Scripted:
    """The user, as a script: each question must contain the expected words."""

    def __init__(self, answers: Sequence[tuple[str, Answer]]) -> None:
        self.texts = setup_texts("it")
        self.browser_language = "it"
        self.answers = list(answers)
        self.said: list[str] = []
        self.asked: list[Question] = []

    def say(self, text: str) -> None:
        self.said.append(text)

    async def ask(self, question: Question) -> str:
        self.said.append(question.text)
        self.asked.append(question)
        assert self.answers, f"unexpected question: {question.text}"
        expected, answer = self.answers.pop(0)
        assert expected in question.text, f"expected {expected!r}, asked: {question.text}"
        if not callable(answer):
            return answer
        result = answer(question)
        return await result if inspect.isawaitable(result) else result


class FakeShell:
    def __init__(self) -> None:
        self.ran: list[list[str]] = []
        self.hooks: dict[tuple[str, ...], Callable[[], None]] = {}
        self.answers: dict[tuple[str, ...], tuple[int, str]] = {
            ("loginctl", "show-user"): (0, "Linger=no\n"),
            ("podman", "image", "exists"): (1, ""),
            ("podman", "ps"): (0, "[]"),
        }

    async def run(self, args: Sequence[str], *, timeout: float | None = 120) -> tuple[int, str]:
        self.ran.append(list(args))
        for prefix, hook in self.hooks.items():
            if tuple(args[: len(prefix)]) == prefix:
                hook()
        for prefix, answer in self.answers.items():
            if tuple(args[: len(prefix)]) == prefix:
                return answer
        return 0, ""


class World:
    """The computer and its surroundings, as the setup sees them."""

    def __init__(self, fake_ha: FakeHomeAssistant, tmp_path: Path) -> None:
        self.fake_ha = fake_ha
        self.shell = FakeShell()
        self.places = Places(tmp_path / "quadlet", tmp_path / "systemd", tmp_path / "data")
        self.config_dir = tmp_path / "config"
        self.serving = False
        self.voice_here = False
        # (address, port) where some other program already listens.
        self.busy: set[tuple[str, int]] = set()
        self.copied: list[Path] = []
        # The folders whose integration is not this one's: a copy makes it so.
        self.old_integration: set[Path] = set()
        self.integration_version = "0.2.0"
        self.shell.hooks[("systemctl", "--user", "restart", "bartimaeus.service")] = self._serve
        self.warm_ups: list[tuple[str, str, str, Any]] = []
        self.warm_up_refused = False
        self.alias_requests: list[list[str]] = []
        self.prepared: list[tuple[str, str, str]] = []
        self.aloud: list[tuple[str, dict[str, Any] | None]] = []
        self.preparation_fails = False

    def _serve(self) -> None:
        self.serving = True

    def tools(self, *, this_computer: bool = True, houses: list[Found] | None = None) -> Tools:
        async def find() -> list[Found]:
            return houses if houses is not None else [Found(self.fake_ha.base_url, "Casa")]

        async def wyoming(host: str, port: int) -> bool:
            return self.voice_here

        async def port_open(host: str, port: int) -> bool:
            return (host, port) in self.busy

        async def check_key(key: str, model: str) -> tuple[str, str] | None:
            return None if key == "sk-good" else ("rejected", "401")

        async def serve_answers(url: str, secret: str) -> bool:
            return self.serving

        async def no_sleep(seconds: float) -> None:
            # Without waiting, but letting the other tasks run, as a real wait does.
            await asyncio.sleep(0)

        async def warm_up(
            method: str, url: str, secret: str, body: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            """Plays `bartimaeus serve`: one sentence heard at each look."""
            if self.warm_up_refused:
                raise HAError("Bartimaeus answered 400 to the warm-up")
            self.warm_ups.append((method, url, secret, body))
            lines = self.warm_ups[0][3]["lines"]
            looks = sum(1 for m, *_ in self.warm_ups if m == "GET")
            heard = [
                {"say": "Tapparella cucina", "heard": "Tapparela cucina",
                 "learned": [["tapparela", "tapparella"]]},
                {"say": "Sì", "heard": "Sì.", "learned": []},
            ][:looks]  # fmt: skip
            return {"active": looks < 2, "lines": lines, "heard": heard}

        async def propose_aliases(
            key: str, model: str, items: list[Any], catalog: Any, language: Any
        ) -> dict[str, str]:
            self.alias_requests.append([item.entity.entity_id for item in items])
            return {}

        async def ask_aloud(
            method: str, url: str, secret: str, body: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            """Plays `serve` with the setup's question: nobody answers aloud."""
            self.aloud.append((method, body))
            return {"active": method != "DELETE", "answer": None}

        async def prepare_words(key: str, model: str, code: str) -> None:
            """Plays Claude: the English pack and the Italian texts, said to be German."""
            self.prepared.append((key, model, code))
            if self.preparation_fails:
                raise LanguagePreparationError("Claude API error: overloaded")
            folder = prepared_folder()
            assert folder is not None
            (folder / "setup").mkdir(parents=True, exist_ok=True)
            pack = resources.files("bartimaeus.languages") / "packs" / "en.json"
            (folder / f"{code}.json").write_text(
                json.dumps({**json.loads(pack.read_text("utf-8")), "code": code, "name": "German"})
            )
            texts = resources.files("bartimaeus.setup") / "texts" / "it.json"
            data = json.loads(texts.read_text("utf-8"))
            data |= {"language": code, "piper_voice": "", "words_ready": "Fertig."}
            (folder / "setup" / f"{code}.json").write_text(json.dumps(data))

        return Tools(
            shell=self.shell,
            places=self.places,
            find_houses=find,
            is_home_assistant=discovery.is_home_assistant,
            wyoming_answers=wyoming,
            port_open=port_open,
            podman=lambda: "ok",
            gpu=lambda: "ok",
            is_this_computer=lambda host: this_computer,
            address_towards=lambda host: "10.0.0.25",
            copy_integration=self._copy,
            integration_differs=lambda folder: (
                folder in self.old_integration or folder not in self.copied
            ),
            integration_version=lambda: self.integration_version,
            sleep=no_sleep,
            check_key=check_key,
            serve_answers=serve_answers,
            warm_up=warm_up,
            propose_aliases=propose_aliases,
            prepare_words=prepare_words,
            ask_aloud=ask_aloud,
        )

    def _copy(self, folder: Path) -> None:
        self.copied.append(folder)
        self.old_integration.discard(folder)

    def installer(self, talk: Scripted, **tools: Any) -> Installer:
        return Installer(
            talk,
            self.tools(**tools),
            config_dir=self.config_dir,
            page_origin=ORIGIN,
            model="claude-haiku-5-5",
            policy=load_policy(),
        )

    def sign_in(self, question: Question) -> str:
        """Plays Home Assistant's login page: a code for the client that asked."""
        assert question.url is not None
        query = parse_qs(urlsplit(question.url).query)
        assert query["redirect_uri"] == [f"{ORIGIN}/auth/callback"]
        code = f"code-{len(self.fake_ha.auth_codes) + len(self.fake_ha.refresh_tokens)}"
        self.fake_ha.auth_codes[code] = query["client_id"][0]
        return code


@pytest.fixture
def world(fake_ha: FakeHomeAssistant, tmp_path: Path) -> World:
    return World(fake_ha, tmp_path)


async def until_cancelled(question: Question) -> str:
    """The user does not press the button: the setup ends the question itself."""
    await asyncio.Event().wait()
    return "ok"


def voice_in_home_assistant(fake_ha: FakeHomeAssistant) -> None:
    fake_ha.engines = {
        "stt": [
            {"engine_id": "stt.demo_stt", "supported_languages": []},
            {"engine_id": "stt.faster_whisper", "supported_languages": ["it"]},
        ],
        "tts": [
            {"engine_id": "tts.google_translate_it", "supported_languages": ["it"]},
            {"engine_id": "tts.piper", "supported_languages": ["it_IT"]},
        ],
    }
    fake_ha.voices["tts.piper"] = [
        {"voice_id": "it_IT-riccardo-x_low", "name": "riccardo"},
        {"voice_id": "it_IT-paola-medium", "name": "paola"},
    ]
    for entity in ("stt.faster_whisper", "tts.piper"):
        fake_ha.data["entity_registry"].append({"entity_id": entity, "platform": "wyoming"})


def ha_config_folder(fake_ha: FakeHomeAssistant, tmp_path: Path) -> Path:
    """Home Assistant's folder on this computer, with this house's saved settings."""
    folder = tmp_path / "ha-config"
    (folder / ".storage").mkdir(parents=True)
    (folder / ".storage" / "core.config").write_text(json.dumps({"data": fake_ha.location}))
    fake_ha.config_dir = str(folder)
    return folder


def restart_loads_the_integration(fake_ha: FakeHomeAssistant) -> None:
    async def on_service(message: dict[str, Any]) -> None:
        if (message["domain"], message["service"]) == ("homeassistant", "restart"):
            fake_ha.integrations.add("bartimaeus")

    fake_ha.on_service = on_service


async def test_a_whole_setup_on_one_computer(
    world: World, fake_ha: FakeHomeAssistant, tmp_path: Path
) -> None:
    voice_in_home_assistant(fake_ha)
    folder = ha_config_folder(fake_ha, tmp_path)
    restart_loads_the_integration(fake_ha)
    # A pipeline with Bartimaeus where Home Assistant runs the simple commands by itself.
    fake_ha.data["pipelines"] = [
        {
            "id": "old",
            "name": "Vecchia",
            "conversation_engine": "conversation.bartimaeus",
            "language": "it",
            "prefer_local_intents": True,
        }
    ]
    talk = Scripted(
        [
            ("Ho trovato Home Assistant «Casa»", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-bad"),
            ("chiave di Claude", "sk-good"),
            ("faster_whisper", "yes"),
            ("come servizio", "yes"),
            ("linger", "yes"),
            ("copio i suoi file", "yes"),
            ("Creo l'assistente vocale «Bartimaeus»", "yes"),
            ("Ada amministra Home Assistant", "yes"),
            ("Che ruolo do a Bruno?", "teen"),
            ("«Vecchia»", "yes"),
            ("«Presa caldaia» sembra più delicato", "yes"),
            ("«Tapparella soggiorno»", "yes"),
            ("prove guidate", "yes"),
            ("Ferma le prove", until_cancelled),
        ]
    )

    assert await world.installer(talk).run() is True

    assert talk.answers == []
    assert "Claude non accetta questa chiave (401)" in " ".join(talk.said)
    assert talk.said[-1].startswith("Finito!")
    # Once the voice works, the yes/no and choice questions are asked aloud too.
    said = " ".join(talk.said)
    assert "le prossime domande te le faccio anche a voce" in said
    asked_aloud = [body["text"] for method, body in world.aloud if method == "POST" and body]
    assert any("Ada" in text for text in asked_aloud)
    assert all(
        method != "POST" or body["kind"] in ("yes_no", "choice")
        for method, body in world.aloud
        if body
    )
    assert world.aloud[-1] == ("DELETE", None)
    # The warm-up, on Bartimaeus: names of the house, then yes and no.
    method, address, _, body = world.warm_ups[0]
    assert (method, address) == ("POST", "http://127.0.0.1:8765")
    kinds = [line["kind"] for line in body["lines"]]
    assert kinds[-3:] == ["yes", "no", "no"]
    assert [line["say"] for line in body["lines"][-3:]] == ["Sì", "No", "Annulla"]
    assert kinds.count("name") >= 3
    said = " ".join(talk.said)
    assert "Hai detto «Tapparella cucina»: ho sentito «Tapparela cucina»." in said
    assert "Imparato: «tapparela» vuol dire «tapparella»." in said
    assert "Prove finite: ho imparato una correzione." in said
    saved = installation.load(world.config_dir)
    assert saved.ha_url == fake_ha.base_url
    assert saved.ha_client_id == CLIENT_ID
    assert fake_ha.refresh_tokens[saved.ha_refresh_token or ""] == CLIENT_ID
    assert saved.claude_key == "sk-good"
    assert saved.secret and len(saved.secret) >= 32
    assert {secret for _, _, secret, _ in world.warm_ups} == {saved.secret}
    assert saved.warm_up_done
    assert (saved.serve_host, saved.serve_port) == ("127.0.0.1", 8765)
    assert saved.roles == {"u-ada": "adult", "u-bruno": "teen"}
    # Bartimaeus as a service, starting at every boot.
    assert (world.places.systemd / "bartimaeus.service").read_text() == serve_unit(
        listen="127.0.0.1", port=8765
    )
    assert ["systemctl", "--user", "enable", "bartimaeus.service"] in world.shell.ran
    assert ["loginctl", "enable-linger"] in world.shell.ran
    # The voice Home Assistant had: no services of its own.
    assert not world.places.quadlet.exists()
    # The integration, copied into this house's folder, then connected with the secret.
    assert world.copied == [folder]
    flows = [m for m in fake_ha.received if m["type"] == "flow"]
    assert flows == [
        {
            "type": "flow",
            "handler": "bartimaeus",
            "data": {"url": "http://127.0.0.1:8765", "secret": saved.secret},
        }
    ]
    # The pipeline, preferred, with the voice of the house's language.
    ours = next(p for p in fake_ha.data["pipelines"] if p["name"] == "Bartimaeus")
    assert fake_ha.preferred_pipeline == ours["id"]
    assert {
        k: ours[k] for k in ("conversation_engine", "language", "stt_engine", "tts_engine")
    } == {
        "conversation_engine": "conversation.bartimaeus",
        "language": "it",
        "stt_engine": "stt.faster_whisper",
        "tts_engine": "tts.piper",
    }
    assert (ours["stt_language"], ours["tts_language"], ours["tts_voice"]) == (
        "it",
        "it_IT",
        "it_IT-paola-medium",
    )
    assert ours["prefer_local_intents"] is False
    old = next(p for p in fake_ha.data["pipelines"] if p["id"] == "old")
    assert old["prefer_local_intents"] is False
    assert old["name"] == "Vecchia"
    # The fixes: a plug that heats is yellow for Bartimaeus, and Assist
    # recognizes the living room blind by name again.
    assert saved.risks == {"switch.presa_caldaia": "yellow"}
    aliases = fake_ha.data["entity_details"]["cover.tapparella_soggiorno"]["aliases"]
    assert aliases == ["persiana del salotto", None]
    assert world.alias_requests == []


async def test_a_second_run_asks_nothing(
    world: World, fake_ha: FakeHomeAssistant, tmp_path: Path
) -> None:
    voice_in_home_assistant(fake_ha)
    ha_config_folder(fake_ha, tmp_path)
    restart_loads_the_integration(fake_ha)
    first = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("faster_whisper", "yes"),
            ("come servizio", "yes"),
            ("linger", "no"),
            ("copio i suoi file", "yes"),
            ("Creo l'assistente vocale", "yes"),
            ("Ada", "yes"),
            ("Bruno", "guest"),
            ("Presa caldaia", "no"),
            ("Tapparella soggiorno", "no"),
            ("prove guidate", "no"),
        ]
    )
    assert await world.installer(first).run() is True
    assert installation.load(world.config_dir).declined == (
        "risk:switch.presa_caldaia",
        "name:cover.tapparella_soggiorno",
    )

    again = Scripted([("faster_whisper", "yes"), ("cambiare il ruolo", KEEP_ROLES)])
    assert await world.installer(again).run() is True
    assert again.answers == []
    said = " ".join(again.said)
    for already in ("come l'altra volta", "Sono già entrato", "c'è già e funziona", "in ascolto"):
        assert already in said
    assert "Ruoli salvati" not in said
    # The roles given the first time can be changed, but nobody has to.
    change = next(q for q in again.asked if "cambiare il ruolo" in q.text)
    assert change.options == (
        (KEEP_ROLES, "Nessuno: vanno bene così"),
        ("u-ada", "Ada: ora è adulto"),
        ("u-bruno", "Bruno: ora è ospite"),
    )

    later = Scripted(
        [
            ("faster_whisper", "yes"),
            ("cambiare il ruolo", "u-bruno"),
            ("Che ruolo do a Bruno?", "teen"),
            ("cambiare il ruolo", KEEP_ROLES),
        ]
    )
    assert await world.installer(later).run() is True
    assert later.answers == []
    assert "Fatto: Bruno ora è adolescente." in later.said
    assert installation.load(world.config_dir).roles == {"u-ada": "adult", "u-bruno": "teen"}


async def test_a_warm_up_that_does_not_start_leaves_the_rest_done(
    world: World, fake_ha: FakeHomeAssistant, tmp_path: Path
) -> None:
    voice_in_home_assistant(fake_ha)
    ha_config_folder(fake_ha, tmp_path)
    restart_loads_the_integration(fake_ha)
    world.warm_up_refused = True
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("faster_whisper", "yes"),
            ("come servizio", "yes"),
            ("linger", "no"),
            ("copio i suoi file", "yes"),
            ("Creo l'assistente vocale", "yes"),
            ("Ada", "yes"),
            ("Bruno", "guest"),
            ("Presa caldaia", "no"),
            ("Tapparella soggiorno", "no"),
            ("prove guidate", "yes"),
        ]
    )
    assert await world.installer(talk).run() is True
    said = " ".join(talk.said)
    assert "Le prove guidate non sono partite (Bartimaeus answered 400 to the warm-up)" in said
    assert talk.said[-1].startswith("Finito!")
    # Asked again next time.
    assert not installation.load(world.config_dir).warm_up_done


async def test_another_computer_gets_whisper_and_piper_and_hacs(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    def whisper_started() -> None:
        world.voice_here = True

    world.shell.hooks[("systemctl", "--user", "restart", "bartimaeus-whisper.service")] = (
        whisper_started
    )
    world.shell.hooks[("systemctl", "--user", "restart", "bartimaeus-piper.service")] = lambda: (
        voice_in_home_assistant(fake_ha)
    )

    fake_ha.hacs = [{"id": "1", "full_name": "someone/else", "installed": True}]
    restart_loads_the_integration(fake_ha)

    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("Devo scaricare circa 4 GB", "yes"),
            ("come servizio", "yes"),
            ("linger", "no"),
            ("posso aggiungere io Bartimaeus", "yes"),
            ("carichi l'integrazione", "yes"),
            ("Creo l'assistente vocale", "no"),
            ("Ada", "yes"),
            ("Bruno", "adult"),
            ("Presa caldaia", "no"),
            ("Tapparella soggiorno", "no"),
            ("prove guidate", "no"),
        ]
    )

    assert await world.installer(talk, this_computer=False).run() is True

    assert talk.asked[6].kind == "yes_no"
    assert "github.com/flongo82/bartimaeus" in talk.asked[6].text
    assert fake_ha.hacs[-1] == {
        "id": "1001",
        "full_name": "flongo82/bartimaeus",
        "installed": True,
        "pending_upgrade": False,
    }
    whisper = (world.places.quadlet / "bartimaeus-whisper.container").read_text()
    assert "PublishPort=10.0.0.25:10300:10300" in whisper
    assert "AddDevice=nvidia.com/gpu=all" in whisper
    assert "--device cuda --language it" in whisper
    assert "[Install]" in whisper
    # The names of the house, for Whisper and for Bartimaeus's echo check.
    assert "Environment=WYO_WHISPER_INITIAL_PROMPT_FILE=/data/prompt.txt" in whisper
    prompt = (world.places.data / "whisper" / "prompt.txt").read_text()
    assert prompt.startswith("Sì, No, Annulla. Soggiorno, salotto, Cucina")
    assert "Tapparella cucina" in prompt
    assert installation.load(world.config_dir).speech_hints == prompt
    piper = (world.places.quadlet / "bartimaeus-piper.container").read_text()
    assert "PublishPort=10.0.0.25:10200:10200" in piper
    assert "Exec=--voice it_IT-paola-medium" in piper
    ran = [" ".join(args) for args in world.shell.ran]
    assert any(r.startswith("podman pull --quiet docker.io/rhasspy/wyoming-whisper") for r in ran)
    assert any("nvidia-cudnn-cu12" in r for r in ran)
    flows = [m["data"] for m in fake_ha.received if m["type"] == "flow"]
    assert flows[:2] == [{"host": "10.0.0.25", "port": 10300}, {"host": "10.0.0.25", "port": 10200}]
    assert flows[2]["url"] == "http://10.0.0.25:8765"
    assert "Bartimaeus è in ascolto per Home Assistant su http://10.0.0.25:8765." in talk.said
    # No pipeline, as the user said.
    assert fake_ha.preferred_pipeline is None


async def test_a_user_who_is_not_an_administrator_is_asked_again(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    fake_ha.user = {"id": "u-bruno", "name": "Bruno", "is_admin": False}

    def sign_in_as_ada(question: Question) -> str:
        fake_ha.user = {"id": "u-ada", "name": "Ada", "is_admin": True}
        return world.sign_in(question)

    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("entra in Home Assistant", sign_in_as_ada),
            ("chiave di Claude", "sk-good"),
            ("Devo scaricare", "no"),
            ("come servizio", "no"),
        ]
    )
    assert await world.installer(talk).run() is False
    said = " ".join(talk.said)
    assert "Bruno non è un amministratore" in said
    assert "Senza voce Bartimaeus funziona solo per scritto" in said
    assert talk.said[-1].startswith("Mi fermo qui")
    # What was done stays: next time it starts from there.
    saved = installation.load(world.config_dir)
    assert saved.signed_in
    assert saved.claude_key == "sk-good"


async def test_without_podman_it_says_what_is_missing(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    tools = world.tools()
    tools.podman = lambda: "missing"
    installer = world.installer(
        Scripted(
            [
                ("Ho trovato", "yes"),
                ("entra in Home Assistant", world.sign_in),
                ("chiave di Claude", "sk-good"),
            ]
        )
    )
    installer.tools = tools
    assert await installer.run() is False
    assert any("manca Podman" in s for s in installer.talk.said)  # type: ignore[attr-defined]


THEIRS = "# Written by someone else\n[Container]\nContainerName=theirs\n"


def up_to_the_voice(world: World, *after: tuple[str, Answer]) -> Scripted:
    return Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            *after,
        ]
    )


async def test_a_whisper_unit_of_someone_else_is_left_alone(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    # The developers' sandbox once had units by the setup's names.
    world.places.quadlet.mkdir(parents=True)
    theirs = world.places.quadlet / "bartimaeus-piper.container"
    theirs.write_text(THEIRS)
    talk = up_to_the_voice(world, ("come servizio", "no"))
    assert await world.installer(talk).run() is False
    said = " ".join(talk.said)
    assert f"mi servirebbe il servizio {theirs}, ma c'è già e non l'ho scritto io" in said
    assert "Senza voce Bartimaeus funziona solo per scritto" in said
    assert theirs.read_text() == THEIRS
    assert not (world.places.quadlet / "bartimaeus-whisper.container").exists()
    assert not any(args[:2] == ["podman", "pull"] for args in world.shell.ran)


async def test_a_port_another_program_uses_is_left_alone(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    world.busy.add(("127.0.0.1", 10200))
    talk = up_to_the_voice(world, ("come servizio", "no"))
    assert await world.installer(talk).run() is False
    said = " ".join(talk.said)
    assert "mi servirebbe la porta 10200 su 127.0.0.1, ma la usa già un altro programma" in said
    assert not world.places.quadlet.exists()


async def test_the_setups_own_whisper_and_piper_are_used_without_asking(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    world.places.quadlet.mkdir(parents=True)
    (world.places.quadlet / "bartimaeus-whisper.container").write_text(
        whisper_unit(world.places, listen="127.0.0.1", language="it", card=False)
    )
    (world.places.quadlet / "bartimaeus-piper.container").write_text(
        piper_unit(world.places, listen="127.0.0.1", voice="it_IT-paola-medium")
    )
    world.voice_here = True
    talk = up_to_the_voice(world, ("come servizio", "no"))
    assert await world.installer(talk).run() is False
    assert talk.answers == []
    said = " ".join(talk.said)
    assert "non ho installato io" not in said
    assert "Ho aggiunto" in said


def stop(question: Question) -> str:
    raise Stop


async def test_a_port_another_program_uses_moves_bartimaeus(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    # 8766 is the setup's own page: the next one is 8767.
    world.busy.add(("127.0.0.1", 8765))
    talk = up_to_the_voice(
        world, ("Devo scaricare", "no"), ("come servizio", "yes"), ("linger", stop)
    )
    assert await world.installer(talk).run() is False
    assert "La porta 8765 la usa già un altro programma: Bartimaeus ascolterà sulla 8767" in (
        " ".join(talk.said)
    )
    unit = (world.places.systemd / "bartimaeus.service").read_text()
    assert "--port 8767" in unit
    assert installation.load(world.config_dir).serve_port == 8767


async def test_a_service_unit_of_someone_else_stops_the_setup(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    world.places.systemd.mkdir(parents=True)
    theirs = world.places.systemd / "bartimaeus.service"
    theirs.write_text(THEIRS)
    talk = up_to_the_voice(world, ("Devo scaricare", "no"))
    assert await world.installer(talk).run() is False
    assert f"Il servizio {theirs} c'è già e non l'ho scritto io" in " ".join(talk.said)
    assert theirs.read_text() == THEIRS


def test_a_unit_of_someone_else_is_never_overwritten(world: World) -> None:
    world.places.systemd.mkdir(parents=True)
    theirs = world.places.systemd / "bartimaeus.service"
    theirs.write_text(THEIRS)
    services = Services(world.shell, world.places)
    with pytest.raises(UnitNotOurs):
        services.write_unit(world.places.systemd, "bartimaeus.service", "new")
    assert theirs.read_text() == THEIRS
    ours = serve_unit(listen="127.0.0.1", port=8765)
    theirs.write_text(ours)
    services.write_unit(
        world.places.systemd, "bartimaeus.service", "# Written by `bartimaeus setup`: x"
    )
    assert theirs.read_text().startswith("# Written by `bartimaeus setup`")


async def test_no_house_found_asks_the_address(world: World, fake_ha: FakeHomeAssistant) -> None:
    talk = Scripted(
        [
            ("Scrivimi l'indirizzo", "http://127.0.0.1:9"),
            ("Scrivimi l'indirizzo", fake_ha.base_url),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("Devo scaricare", "no"),
            ("come servizio", "no"),
        ]
    )
    assert await world.installer(talk, houses=[]).run() is False
    assert "A http://127.0.0.1:9 non risponde Home Assistant" in " ".join(talk.said)
    assert installation.load(world.config_dir).ha_url == fake_ha.base_url


async def test_a_house_without_a_name_is_shown_by_its_address(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    def stop(question: Question) -> str:
        raise Stop

    talk = Scripted(
        [
            (f"Ho trovato Home Assistant a {fake_ha.base_url}. È la tua casa?", "no"),
            ("Scrivimi l'indirizzo", stop),
        ]
    )
    assert await world.installer(talk, houses=[Found(fake_ha.base_url, None)]).run() is False
    # Once, not as a name too.
    assert " ".join(talk.said).count(fake_ha.base_url) == 1


async def test_an_integration_set_up_by_hand_is_replaced_only_with_a_yes(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    voice_in_home_assistant(fake_ha)
    fake_ha.integrations.add("bartimaeus")
    fake_ha.config_entries.append(
        {"entry_id": "by-hand", "domain": "bartimaeus", "title": "Bartimaeus", "state": "loaded"}
    )
    world.serving = True
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("faster_whisper", "yes"),
            ("impostata a mano", "no"),
        ]
    )
    assert await world.installer(talk).run() is False
    assert [e["entry_id"] for e in fake_ha.config_entries] == ["by-hand"]


def test_the_integration_is_copied_whole(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "manifest.json").write_text("{}")
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "x.pyc").write_text("")
    target = tmp_path / "ha" / "custom_components" / "bartimaeus"
    target.mkdir(parents=True)
    (target / "old.py").write_text("")

    copy_integration(tmp_path / "ha", source)

    assert sorted(p.name for p in target.iterdir()) == ["manifest.json"]
    assert [p.name for p in target.parent.iterdir()] == ["bartimaeus"]


def test_the_integration_is_compared_file_by_file(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "translations").mkdir(parents=True)
    (source / "manifest.json").write_text('{"version": "1.2.3"}')
    (source / "translations" / "it.json").write_text("{}")
    ha = tmp_path / "ha"

    assert integration_differs(ha, source)
    copy_integration(ha, source)
    assert not integration_differs(ha, source)
    (ha / "custom_components" / "bartimaeus" / "__pycache__").mkdir()
    assert not integration_differs(ha, source)
    (source / "translations" / "it.json").write_text('{"x": 1}')
    assert integration_differs(ha, source)
    assert integration_version(source) == "1.2.3"


# The integration's files, for each version of its manifest. Home Assistant on
# another computer is told to copy them again when its version is not this one's:
# a change to the files needs a new version. A test that fails here asks for one.
INTEGRATION_FINGERPRINTS = {
    "0.2.0": "fb0a65d75ef01c00cae1bebe982fb46f8e677890a4b7f6aac1e9982696c48fe3",
}


def test_a_change_to_the_integration_changes_its_version() -> None:
    from bartimaeus.setup.computer import integration_source

    source = integration_source()
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            digest.update(str(path.relative_to(source)).encode() + b"\0" + path.read_bytes())
    version = integration_version(source)
    assert INTEGRATION_FINGERPRINTS.get(version) == digest.hexdigest(), (
        f"The integration changed: give it a version after {version} in manifest.json, "
        f"and add it here with {digest.hexdigest()!r}."
    )


def test_the_integration_shipped_is_the_repository_one() -> None:
    from bartimaeus.setup.computer import integration_source

    assert (integration_source() / "manifest.json").is_file()


async def test_the_page_drives_the_setup(
    world: World, fake_ha: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real page: the printed link, the answers, the sign-in's way back."""
    monkeypatch.setattr(run, "LAST_WORDS", 0)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    answers = {
        "Ho trovato": "yes",
        "chiave di Claude": "sk-good",
        "Devo scaricare": "no",
        "come servizio": "no",
    }
    said: list[str] = []

    async def browser(link: str) -> None:
        origin = link.split("/?")[0]
        # unsafe: cookies for an IP address, as browsers keep them.
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(
            headers={"Accept-Language": "it-IT,it"}, cookie_jar=jar
        ) as session:
            async with session.get(link) as response:
                assert response.status == 200
            while True:
                async with session.get(f"{origin}/api/state") as response:
                    state = await response.json()
                said[:] = [s["text"] for s in state["said"]]
                question = state["question"]
                if question is None:
                    if state["finished"]:
                        return
                    await asyncio.sleep(0.01)
                    continue
                if question["kind"] == "link":
                    # Home Assistant's login page, then back to the page.
                    query = parse_qs(urlsplit(question["url"]).query)
                    fake_ha.auth_codes["c-1"] = query["client_id"][0]
                    back = f"{query['redirect_uri'][0]}?code=c-1&state={query['state'][0]}"
                    async with session.get(back) as response:
                        assert response.status == 200
                    continue
                value = next(a for words, a in answers.items() if words in said[-1])
                async with session.post(
                    f"{origin}/api/answer",
                    json={"id": question["id"], "value": value},
                    headers={"Origin": origin},
                ) as response:
                    assert (await response.json())["accepted"]

    settings = Settings(config_dir=world.config_dir, model="claude-haiku-5-5")
    code = await asyncio.wait_for(
        run.run_setup(settings, port=port, tools=world.tools(), opened=browser), 10
    )
    assert code == 1
    assert said[0].startswith("Ciao, sono Bartimaeus")
    assert "(entrato in Home Assistant)" in said
    assert "(chiave incollata, nascosta)" in said
    assert "sk-good" not in said
    assert said[-1].startswith("Mi fermo qui")
    assert installation.load(world.config_dir).signed_in


async def test_whisper_gets_the_new_names_of_the_house(
    world: World, fake_ha: FakeHomeAssistant, tmp_path: Path
) -> None:
    """The setup's Whisper, already there: a new name in the house restarts it."""
    voice_in_home_assistant(fake_ha)
    ha_config_folder(fake_ha, tmp_path)
    restart_loads_the_integration(fake_ha)
    world.places.quadlet.mkdir(parents=True)
    (world.places.quadlet / "bartimaeus-whisper.container").write_text(
        whisper_unit(world.places, listen="127.0.0.1", language="it", card=True)
    )
    (world.places.data / "whisper").mkdir(parents=True)
    (world.places.data / "whisper" / "prompt.txt").write_text("Sì, No, Annulla. Vecchia casa")
    world.voice_here = True
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("faster_whisper", "yes"),
            ("come servizio", "no"),
        ]
    )
    assert await world.installer(talk).run() is False
    assert "Ho dato a Whisper i nomi della casa" in " ".join(talk.said)
    assert ["systemctl", "--user", "restart", "bartimaeus-whisper.service"] in world.shell.ran
    prompt = (world.places.data / "whisper" / "prompt.txt").read_text()
    assert "Tapparella cucina" in prompt
    assert installation.load(world.config_dir).speech_hints == prompt


def voice_starts_here(world: World, fake_ha: FakeHomeAssistant) -> None:
    """Whisper and Piper answer once started, and Home Assistant then has their voices."""

    def started() -> None:
        world.voice_here = True
        voice_in_home_assistant(fake_ha)

    for unit in ("bartimaeus-whisper.service", "bartimaeus-piper.service"):
        world.shell.hooks[("systemctl", "--user", "restart", unit)] = started


@pytest.mark.parametrize(
    ("unreachable", "reaches"),
    [
        # Podman: the container calls the computer host.containers.internal.
        ({"127.0.0.1"}, "host.containers.internal"),
        # Docker, with host.docker.internal set.
        ({"127.0.0.1", "host.containers.internal"}, "host.docker.internal"),
        # Docker without it: the computer's network address, through the bridge.
        ({"127.0.0.1", "host.containers.internal", "host.docker.internal"}, "10.0.0.25"),
    ],
)
async def test_home_assistant_in_a_container_with_its_own_network(
    world: World,
    fake_ha: FakeHomeAssistant,
    tmp_path: Path,
    unreachable: set[str],
    reaches: str,
) -> None:
    fake_ha.unreachable = unreachable
    ha_config_folder(fake_ha, tmp_path)
    restart_loads_the_integration(fake_ha)
    voice_starts_here(world, fake_ha)
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("Devo scaricare", "yes"),
            ("come servizio", "yes"),
            ("linger", "no"),
            ("copio i suoi file", "yes"),
            ("Creo l'assistente vocale", "no"),
            ("Ada", "yes"),
            ("Bruno", "guest"),
            ("Presa caldaia", "no"),
            ("Tapparella soggiorno", "no"),
            ("prove guidate", "no"),
        ]
    )

    assert await world.installer(talk).run() is True

    said = " ".join(talk.said)
    assert "in un contenitore con una rete sua" in said
    saved = installation.load(world.config_dir)
    assert saved.ha_reaches == reaches
    # The services listen on the computer's network address...
    for unit in ("bartimaeus-whisper.container", "bartimaeus-piper.container"):
        assert "PublishPort=10.0.0.25:" in (world.places.quadlet / unit).read_text()
    assert (world.places.systemd / "bartimaeus.service").read_text() == serve_unit(
        listen="10.0.0.25", port=8765
    )
    assert saved.serve_host == "10.0.0.25"
    # ...and Home Assistant reaches them by the name that worked.
    created = [m["data"] for m in fake_ha.received if m["type"] == "flow"]
    assert {"host": reaches, "port": 10300} in created
    assert {"host": reaches, "port": 10200} in created
    assert created[-1] == {"url": f"http://{reaches}:8765", "secret": saved.secret}
    assert saved.integration_address == f"http://{reaches}:8765"
    # Every form was closed or used.
    assert fake_ha.flows == {}


async def test_a_container_found_when_connecting_bartimaeus(
    world: World, fake_ha: FakeHomeAssistant, tmp_path: Path
) -> None:
    """The voice was already in Home Assistant: the integration finds the container out."""
    voice_in_home_assistant(fake_ha)
    fake_ha.unreachable = {"127.0.0.1"}
    ha_config_folder(fake_ha, tmp_path)
    restart_loads_the_integration(fake_ha)
    listening: list[str] = []

    async def serve_answers(url: str, secret: str) -> bool:
        listening.append(url)
        return world.serving

    tools = world.tools()
    tools.serve_answers = serve_answers
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("faster_whisper", "yes"),
            ("come servizio", "yes"),
            ("linger", "no"),
            ("copio i suoi file", "yes"),
            ("Creo l'assistente vocale", "no"),
            ("Ada", "yes"),
            ("Bruno", "guest"),
            ("Presa caldaia", "no"),
            ("Tapparella soggiorno", "no"),
            ("prove guidate", "no"),
        ]
    )
    installer = Installer(
        talk, tools, config_dir=world.config_dir, page_origin=ORIGIN,
        model="claude-haiku-5-5", policy=load_policy(),
    )  # fmt: skip
    assert await installer.run() is True
    saved = installation.load(world.config_dir)
    assert saved.ha_reaches == "host.containers.internal"
    assert "--host 10.0.0.25" in (world.places.systemd / "bartimaeus.service").read_text()
    assert listening[-1] == "http://10.0.0.25:8765"
    assert saved.integration_address == "http://host.containers.internal:8765"


async def test_a_firewall_between_two_computers_is_said(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    voice_in_home_assistant(fake_ha)
    fake_ha.integrations.add("bartimaeus")
    fake_ha.unreachable = {"10.0.0.25"}
    world.serving = True
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("faster_whisper", "yes"),
        ]
    )
    assert await world.installer(talk, this_computer=False).run() is False
    said = " ".join(talk.said)
    assert "Home Assistant non raggiunge Bartimaeus all'indirizzo 10.0.0.25:8765" in said
    assert "porta 8765" in said
    assert "contenitore" not in said
    assert installation.load(world.config_dir).ha_reaches is None


# The answers after the pipeline, in the sample house.
THE_REST: list[tuple[str, Answer]] = [
    ("Ada", "yes"),
    ("Bruno", "guest"),
    ("Presa caldaia", "no"),
    ("Tapparella soggiorno", "no"),
    ("prove guidate", "no"),
]


def to_the_integration(world: World, fake_ha: FakeHomeAssistant) -> list[tuple[str, Answer]]:
    """The answers up to the integration, with the voice already in Home Assistant."""
    voice_in_home_assistant(fake_ha)
    world.serving = True
    return [
        ("Ho trovato", "yes"),
        ("entra in Home Assistant", world.sign_in),
        ("chiave di Claude", "sk-good"),
        ("faster_whisper", "yes"),
    ]


async def test_without_hacs_the_files_come_by_hand(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    restart_loads_the_integration(fake_ha)
    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("senza HACS", "ok"),
            ("carichi l'integrazione", "yes"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk, this_computer=False).run() is True
    said = " ".join(talk.said)
    assert "custom_components/bartimaeus di https://github.com/flongo82/bartimaeus" in said
    assert "Home Assistant è ripartito." in said
    assert "L'integrazione Bartimaeus è collegata." in said


async def test_without_a_yes_hacs_is_only_read(world: World, fake_ha: FakeHomeAssistant) -> None:
    """The user would rather add Bartimaeus to HACS themselves: the setup waits for it."""
    fake_ha.hacs = []
    restart_loads_the_integration(fake_ha)

    def downloaded(question: Question) -> str:
        assert fake_ha.hacs is not None
        fake_ha.hacs.append({"full_name": "flongo82/Bartimaeus", "installed": True})
        return "ok"

    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("posso aggiungere io Bartimaeus", "no"),
            ("con HACS, che c'è già", "ok"),
            ("con HACS, che c'è già", downloaded),
            ("carichi l'integrazione", "yes"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk, this_computer=False).run() is True
    assert "In HACS non vedo ancora Bartimaeus tra quelli scaricati." in talk.said
    # HACS was only read.
    hacs = [m for m in fake_ha.received if str(m.get("type", "")).startswith("hacs/")]
    assert {m["type"] for m in hacs} == {"hacs/repositories/list"}


def hacs_messages(fake_ha: FakeHomeAssistant) -> list[dict[str, Any]]:
    return [m for m in fake_ha.received if str(m.get("type", "")).startswith("hacs/")]


async def test_hacs_gets_bartimaeus_after_a_yes(world: World, fake_ha: FakeHomeAssistant) -> None:
    fake_ha.hacs = []
    restart_loads_the_integration(fake_ha)
    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("posso aggiungere io Bartimaeus", "yes"),
            ("carichi l'integrazione", "yes"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk, this_computer=False).run() is True
    assert "Aggiungo Bartimaeus a HACS e lo scarico…" in talk.said
    assert "L'integrazione Bartimaeus è collegata." in talk.said
    changes = [m for m in hacs_messages(fake_ha) if m["type"] != "hacs/repositories/list"]
    assert [{k: v for k, v in m.items() if k != "id"} for m in changes] == [
        {
            "type": "hacs/repositories/add",
            "repository": "https://github.com/flongo82/bartimaeus",
            "category": "integration",
        },
        {"type": "hacs/repository/download", "repository": "1000"},
    ]


async def test_bartimaeus_already_in_hacs_is_only_downloaded(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    fake_ha.hacs = [{"id": "42", "full_name": "flongo82/Bartimaeus", "installed": False}]
    restart_loads_the_integration(fake_ha)
    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("posso aggiungere io Bartimaeus", "yes"),
            ("carichi l'integrazione", "yes"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk, this_computer=False).run() is True
    changes = [m["type"] for m in hacs_messages(fake_ha) if m["type"] != "hacs/repositories/list"]
    assert changes == ["hacs/repository/download"]


@pytest.mark.parametrize(
    ("trouble", "said"),
    [
        ("refuses", "HACS non ha preso il repository"),
        ("download", "HACS non è riuscito a scaricare Bartimaeus (rate limit di GitHub)."),
    ],
)
async def test_when_hacs_fails_the_user_does_it(
    world: World, fake_ha: FakeHomeAssistant, trouble: str, said: str
) -> None:
    fake_ha.hacs = []
    fake_ha.hacs_refuses = trouble == "refuses"
    if trouble == "download":
        fake_ha.hacs_download_error = "rate limit di GitHub"
    restart_loads_the_integration(fake_ha)

    def downloaded(question: Question) -> str:
        assert fake_ha.hacs is not None
        fake_ha.hacs[:] = [{"id": "9", "full_name": "flongo82/bartimaeus", "installed": True}]
        return "ok"

    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("posso aggiungere io Bartimaeus", "yes"),
            ("con HACS, che c'è già", downloaded),
            ("carichi l'integrazione", "yes"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk, this_computer=False).run() is True
    assert any(text.startswith(said) for text in talk.said)
    # Asked once: after a failure, HACS is not offered again.
    assert sum("posso aggiungere io" in q.text for q in talk.asked) == 1


def integration_there(fake_ha: FakeHomeAssistant) -> None:
    """Home Assistant has the integration from an earlier Bartimaeus, not connected."""
    fake_ha.integrations.add("bartimaeus")


async def test_an_integration_copied_here_is_updated_after_a_yes(
    world: World, fake_ha: FakeHomeAssistant, tmp_path: Path
) -> None:
    folder = ha_config_folder(fake_ha, tmp_path)
    integration_there(fake_ha)
    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("non è quella di questo Bartimaeus", "yes"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk).run() is True
    assert world.copied == [folder]
    assert "L'integrazione Bartimaeus è aggiornata." in talk.said
    assert ("homeassistant", "restart") in [
        (m["domain"], m["service"]) for m in fake_ha.received if m["type"] == "call_service"
    ]

    # The same files: nothing to ask about them.
    again = Scripted(
        [
            ("faster_whisper", "yes"),
            ("Creo l'assistente vocale", "no"),
            ("cambiare il ruolo", KEEP_ROLES),
        ]
    )
    assert await world.installer(again).run() is True
    assert not any("aggiorn" in text for text in again.said)


async def test_an_old_integration_can_stay(
    world: World, fake_ha: FakeHomeAssistant, tmp_path: Path
) -> None:
    ha_config_folder(fake_ha, tmp_path)
    integration_there(fake_ha)
    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("non è quella di questo Bartimaeus", "no"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk).run() is True
    assert world.copied == []
    assert "L'integrazione Bartimaeus è collegata." in talk.said


async def test_hacs_updates_the_integration_after_a_yes(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    integration_there(fake_ha)
    fake_ha.hacs = [
        {"id": "7", "full_name": "flongo82/bartimaeus", "installed": True, "pending_upgrade": True}
    ]
    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("HACS ha una versione nuova", "yes"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk, this_computer=False).run() is True
    assert [m["repository"] for m in hacs_messages(fake_ha) if "download" in m["type"]] == ["7"]
    assert "L'integrazione Bartimaeus è aggiornata." in talk.said


async def test_an_integration_copied_by_hand_is_copied_again(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    integration_there(fake_ha)
    fake_ha.integration_version = "0.1.0"

    def copied_again(question: Question) -> str:
        fake_ha.integration_version = "0.2.0"
        return "ok"

    talk = Scripted(
        [
            *to_the_integration(world, fake_ha),
            ("alla versione 0.1.0, questo Bartimaeus è alla 0.2.0", copied_again),
            ("carichi l'integrazione", "yes"),
            ("Creo l'assistente vocale", "no"),
        ]
    )
    talk.answers += THE_REST
    assert await world.installer(talk, this_computer=False).run() is True
    assert "L'integrazione Bartimaeus è aggiornata." in talk.said


async def test_files_that_home_assistant_does_not_load_stop_the_setup(
    world: World, fake_ha: FakeHomeAssistant
) -> None:
    fake_ha.hacs = [{"full_name": "flongo82/bartimaeus", "installed": True}]
    talk = Scripted([*to_the_integration(world, fake_ha), ("carichi l'integrazione", "yes")])
    assert await world.installer(talk, this_computer=False).run() is False
    assert "Home Assistant non ha ancora l'integrazione Bartimaeus." in talk.said
    assert ("homeassistant", "restart") in [
        (m["domain"], m["service"]) for m in fake_ha.received if m["type"] == "call_service"
    ]


GERMAN_VOICES = {
    "de_DE-thorsten-high": {"language": {"family": "de", "region": "DE"}, "quality": "high"},
    "de_DE-thorsten-medium": {"language": {"family": "de", "region": "DE"}, "quality": "medium"},
}


@pytest.fixture
def german_house(world: World, fake_ha: FakeHomeAssistant, tmp_path: Path) -> Iterator[None]:
    """A house that speaks German, which the setup does not have; Piper does."""
    fake_ha.data["language"] = "de"
    use_folder(tmp_path / "languages")
    world.shell.answers[("podman", "run", "--rm", "--entrypoint", "cat")] = (
        0,
        json.dumps(GERMAN_VOICES),
    )
    voice_starts_here(world, fake_ha)
    yield
    use_folder(None)


@pytest.mark.usefixtures("german_house")
async def test_the_words_of_the_house_language_are_prepared_after_the_key(world: World) -> None:
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            # Nothing better than English until the words are there.
            ("the Claude key", "sk-good"),
            ("Devo scaricare", "yes"),
            ("come servizio", "no"),
        ]
    )
    talk.browser_language = None  # type: ignore[assignment]

    assert await world.installer(talk).run() is False

    assert world.prepared == [("sk-good", "claude-haiku-5-5", "de")]
    said = " ".join(talk.said)
    assert 'Home Assistant speaks "de"' in said
    assert "Fertig." in said
    assert talk.texts.code == "de"
    piper = (world.places.quadlet / "bartimaeus-piper.container").read_text()
    assert "Exec=--voice de_DE-thorsten-medium" in piper


@pytest.mark.usefixtures("german_house")
async def test_the_page_keeps_the_browser_language(world: World) -> None:
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("Devo scaricare", "yes"),
            ("come servizio", "no"),
        ]
    )
    assert await world.installer(talk).run() is False
    assert talk.texts.code == "it"
    # The voice is the house's, not the page's.
    piper = (world.places.quadlet / "bartimaeus-piper.container").read_text()
    assert "Exec=--voice de_DE-thorsten-medium" in piper


@pytest.mark.usefixtures("german_house")
async def test_words_that_cannot_be_prepared_do_not_stop_the_setup(world: World) -> None:
    world.preparation_fails = True
    talk = Scripted(
        [
            ("Ho trovato", "yes"),
            ("entra in Home Assistant", world.sign_in),
            ("chiave di Claude", "sk-good"),
            ("Devo scaricare", "yes"),
            ("come servizio", "no"),
        ]
    )
    assert await world.installer(talk).run() is False
    said = " ".join(talk.said)
    assert "Non sono riuscito a preparare le parole di questa lingua (Claude API error" in said
    # Piper has its own list: the voice does not need the prepared words.
    piper = (world.places.quadlet / "bartimaeus-piper.container").read_text()
    assert "Exec=--voice de_DE-thorsten-medium" in piper
