"""The command line, against the sample house or a fake Home Assistant.

No test reads the .env file or writes the real audit log: the settings are
built by hand (with `audit_path` in tmp_path, or None), and the one test that
goes through `main` runs from an empty directory.
"""

import argparse
import asyncio
import json
import socket
import tempfile
from collections.abc import Iterable
from dataclasses import replace
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import pytest

from bartimaeus import cli, installation
from bartimaeus.config import ConfigError, Settings
from bartimaeus.fast_lane import WARM_UP_SENTENCE, FastLane
from bartimaeus.ha.client import HAAuthError
from bartimaeus.installation import Installation
from bartimaeus.languages import get_language, use_folder
from bartimaeus.policy import default_policy_text
from tests.fake_claude import FakeClaude, action, propose, response, text
from tests.fake_ha import TOKEN, FakeHomeAssistant
from tests.test_dialog_fast_lane import CLOSE_KITCHEN_SHUTTER
from tests.test_fast_lane import StubClient

RECOGNIZE = "conversation/agent/homeassistant/debug"


def recognized_sentences(fake_ha: FakeHomeAssistant) -> list[dict[str, Any]]:
    """What the recognizer was asked, without the warm-up at start."""
    return [m for m in fake_ha.commands(RECOGNIZE) if m["sentences"] != [WARM_UP_SENTENCE]]


async def warmed_up(fake_ha: FakeHomeAssistant) -> dict[str, Any]:
    """The warm-up the recognizer got, waiting for it: it runs in the background."""
    for _ in range(500):
        for message in fake_ha.commands(RECOGNIZE):
            if message["sentences"] == [WARM_UP_SENTENCE]:
                return message
        await asyncio.sleep(0.01)
    raise AssertionError("the recognizer was not warmed up")


def settings_for(fake: FakeHomeAssistant) -> Settings:
    # Its own state folder: the tests never touch the house memory of this computer.
    state = Path(tempfile.mkdtemp(prefix="bartimaeus-test-"))
    return Settings(ha_url=fake.base_url, ha_token=TOKEN, exposure="assist", state_dir=state)


def scripted(lines: Iterable[str]) -> cli.ReadLine:
    remaining = iter(lines)

    async def read_line(prompt: str) -> str:
        try:
            line = next(remaining)
        except StopIteration:
            raise EOFError from None
        print(f"{prompt}{line}")
        return line

    return read_line


def test_main_reports_missing_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env to find
    # Nor what `bartimaeus setup` saved on this computer.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for name in ("HA_URL", "HA_TOKEN", "BARTIMAEUS_ENV", "BARTIMAEUS_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)

    assert cli.main(["catalog"]) == 1
    err = capsys.readouterr().err
    assert "HA_URL" in err
    assert "bartimaeus setup" in err
    assert "--sample-house" in err


async def test_catalog_from_home_assistant(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(sample_house=False)
    assert await cli._catalog(settings_for(fake_ha), args) == 0

    out = capsys.readouterr().out
    host = urlsplit(fake_ha.base_url).netloc
    assert out.startswith(
        f"Home Assistant 2026.11.0 ({host}): 13 entities (exposed to Assist), 7 rooms, 2 floors"
    )
    assert "## Soggiorno (aliases: salotto)" in out


async def test_catalog_from_sample_house(capsys: pytest.CaptureFixture[str]) -> None:
    assert await cli._catalog(Settings(), argparse.Namespace(sample_house=True)) == 0
    assert capsys.readouterr().out.startswith("Sample house: 13 entities")


async def test_search_prints_matches_with_state(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(sample_house=False, text="tapparelle", area="salotto", domain=None)
    assert await cli._search(settings_for(fake_ha), args) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("- cover.tapparella_soggiorno | Tapparella soggiorno")
    assert lines[0].endswith("| room: Soggiorno | state: open")


async def test_search_unknown_area(capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(sample_house=True, text="luci", area="cantina", domain=None)
    assert await cli._search(Settings(), args) == 1
    assert "No room or floor matches 'cantina'." in capsys.readouterr().out


async def test_verify_on_the_sample_house(capsys: pytest.CaptureFixture[str]) -> None:
    # 1: there is a safety problem (the boiler plug is green).
    assert await cli._verify(Settings(), argparse.Namespace(sample_house=True)) == 1

    out = capsys.readouterr().out
    assert out.startswith("Sample house: 13 visible entities in 7 rooms, names in Italian.\n")
    assert "For the policy (default): 4 green, 6 yellow, 3 red." in out
    assert '"switch.presa_caldaia" = "yellow"' in out
    assert '"Tapparella soggiorno" (cover.tapparella_soggiorno): only as' in out
    assert "Assist:" not in out  # the sample house has no pipelines


async def test_verify_on_home_assistant(
    fake_ha: FakeHomeAssistant, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy = tmp_path / "policy.toml"
    default = default_policy_text()
    example = '# "switch.boiler_plug" = "red"'
    assert example in default
    policy.write_text(default.replace(example, '"switch.presa_caldaia" = "red"'))
    settings = replace(settings_for(fake_ha), policy_path=policy)

    assert await cli._verify(settings, argparse.Namespace(sample_house=False)) == 0

    out = capsys.readouterr().out
    # The language comes from Home Assistant's settings.
    assert "names in Italian" in out
    assert f"For the policy ({policy})" in out
    assert "Assist: 0 pipelines, 0 with Bartimaeus." in out
    assert "Safety" not in out
    assert "Fast lane (1)" in out


async def test_verify_finds_pipelines_that_go_around_bartimaeus(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.data["entity_registry"].append(
        {"entity_id": "conversation.bartimaeus", "device_id": None, "platform": "bartimaeus"}
    )
    fake_ha.data["pipelines"] = [
        {
            "id": "01a",
            "name": "Bartimaeus",
            "conversation_engine": "conversation.bartimaeus",
            "prefer_local_intents": True,
        },
        {
            "id": "01b",
            "name": "Home Assistant",
            "conversation_engine": "conversation.home_assistant",
        },
    ]

    # 1: a safety problem.
    assert await cli._verify(settings_for(fake_ha), argparse.Namespace(sample_house=False)) == 1

    out = capsys.readouterr().out
    assert "Assist: 2 pipelines, 1 with Bartimaeus." in out
    # First among the safety problems (the other one is the boiler plug).
    safety = out.split("Safety (2)\n- ", 1)[1]
    assert safety.startswith("Assist pipelines with Bartimaeus where Home Assistant runs")
    assert '    "Bartimaeus"\n' in safety
    assert '"Home Assistant"' not in safety
    assert 'turn off "Prefer handling commands locally"' in safety


def chat_args(**overrides: object) -> argparse.Namespace:
    values = {
        "sample_house": True,
        "role": "adult",
        "area": None,
        "details": True,
        "confirm_timeout": 120.0,
        "no_fast_lane": False,
    }
    return argparse.Namespace(**(values | overrides))


async def test_chat_confirms_before_acting(capsys: pytest.CaptureFixture[str]) -> None:
    shutters = [
        "cover.tapparella_soggiorno",
        "cover.tapparella_cucina",
        "cover.tapparella_camera",
        "cover.tapparella_cameretta",
    ]
    claude = FakeClaude(response(propose(action("cover", "close_cover", shutters))))
    read = scripted(["abbassa tutte le tapparelle", "sì", "/quit"])

    assert await cli._chat(Settings(), chat_args(), client=claude, read_line=read) == 0

    out = capsys.readouterr().out
    assert "dry run" in out
    assert (
        "bartimaeus> Chiudo Tapparella soggiorno, Tapparella cucina, Tapparella camera "
        "e Tapparella cameretta. Confermi?"
    ) in out
    assert "policy: confirm, risk yellow" in out
    assert "bartimaeus> Fatto: ho chiuso Tapparella soggiorno" in out
    assert "1 call;" in out
    assert "; cost $" in out
    assert "execution: dry run only, no real action" in out


async def test_chat_second_factor_is_simulated_on_the_terminal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "open_cover", ["cover.basculante_garage"])))
    )
    read = scripted(["apri il garage", "sì", "n"])

    await cli._chat(Settings(), chat_args(details=False), client=claude, read_line=read)

    out = capsys.readouterr().out
    assert "[simulated second factor]" in out
    assert "bartimaeus> Il secondo fattore non è stato confermato, quindi non lo faccio." in out


async def test_chat_as_guest_and_new_conversation(capsys: pytest.CaptureFixture[str]) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"]))),
        response(text("Ciao!")),
    )
    read = scripted(["chiudi la tapparella", "/new", "ciao"])

    await cli._chat(
        Settings(), chat_args(role="guest", details=False), client=claude, read_line=read
    )

    out = capsys.readouterr().out
    assert "role guest" in out
    assert "bartimaeus> Non posso farlo: il ruolo 'guest'" in out
    assert "(new conversation)" in out
    # The new conversation starts from scratch.
    assert len(claude.requests[1]["messages"]) == 1


async def test_chat_confirmation_wait_is_configurable(capsys: pytest.CaptureFixture[str]) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"])))
    )
    read = scripted(["chiudi la tapparella della cucina", "sì"])

    await cli._chat(
        Settings(), chat_args(details=False, confirm_timeout=0), client=claude, read_line=read
    )

    assert "bartimaeus> La richiesta è scaduta" in capsys.readouterr().out


async def test_chat_on_sample_house_applies_confirmed_actions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"]))),
        response(text("È chiusa.")),
    )
    read = scripted(["chiudi la tapparella della cucina", "sì", "com'è la tapparella?"])

    await cli._chat(Settings(), chat_args(details=False), client=claude, read_line=read)

    later = claude.requests[1]["messages"][-1]["content"]
    states = next(b["text"] for b in later if b.get("text", "").startswith("(Current state"))
    assert "- cover.tapparella_cucina: closed (position 0%)" in states
    assert "(dry run: no action really ran)" in capsys.readouterr().out


# --- The language ----------------------------------------------------------------


async def test_chat_speaks_the_language_of_the_sample_house(
    capsys: pytest.CaptureFixture[str],
) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"])))
    )
    read = scripted(["chiudi la tapparella della cucina", "/quit"])

    await cli._chat(Settings(), chat_args(details=False), client=claude, read_line=read)

    out = capsys.readouterr().out
    assert "language Italian" in out
    assert "bartimaeus> Chiudo Tapparella cucina. Confermi?" in out
    assert "in Italian" in claude.requests[0]["system"][0]["text"]


async def test_chat_speaks_the_language_of_the_settings(
    capsys: pytest.CaptureFixture[str],
) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"])))
    )
    read = scripted(["close the kitchen blind", "yes", "/quit"])

    await cli._chat(
        Settings(language="en"), chat_args(details=False), client=claude, read_line=read
    )

    out = capsys.readouterr().out
    assert "language English" in out
    assert "bartimaeus> I'll close Tapparella cucina. Shall I go ahead?" in out
    assert "bartimaeus> Done: I closed Tapparella cucina." in out
    assert "in English" in claude.requests[0]["system"][0]["text"]


async def test_chat_speaks_the_language_of_home_assistant(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.data["language"] = "en-GB"
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"])))
    )
    read = scripted(["close the kitchen blind", "no", "/quit"])

    await cli._chat(
        settings_for(fake_ha),
        chat_args(sample_house=False, details=False),
        client=claude,
        read_line=read,
    )

    out = capsys.readouterr().out
    assert "language English" in out
    assert "bartimaeus> I'll close Tapparella cucina. Shall I go ahead?" in out
    assert "bartimaeus> All right, I won't do anything." in out
    # Home Assistant's recognizer is asked in the same language.
    [recognize] = recognized_sentences(fake_ha)
    assert recognize["language"] == "en"


async def test_chat_prepares_a_house_language_it_does_not_speak(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.data["language"] = "de"
    english = json.loads(
        (resources.files("bartimaeus.languages") / "packs" / "en.json").read_text("utf-8")
    )
    german = {**english, "code": "de", "name": "German"}
    settings = settings_for(fake_ha)

    claude = FakeClaude(response(text(json.dumps(german))))
    args = chat_args(sample_house=False)
    assert await cli._chat(settings, args, client=claude, read_line=scripted([])) == 0

    out = capsys.readouterr().out
    assert "does not have the words for 'de' yet" in out
    assert "language German" in out
    assert (settings.state_dir / "languages" / "de.json").exists()
    # The next time it is there: Claude is not asked again.
    claude = FakeClaude()
    assert await cli._chat(settings, args, client=claude, read_line=scripted([])) == 0
    assert claude.requests == []
    use_folder(None)

    # The language in the settings wins over the house's.
    settings = replace(settings_for(fake_ha), language="it")
    assert await cli._chat(settings, args, client=FakeClaude(), read_line=scripted([])) == 0


# --- Real execution and the audit log --------------------------------------------


def closing_reaction(fake: FakeHomeAssistant) -> Any:
    """Like HA: after close_cover the blind sends its new state."""

    async def react(message: dict[str, Any]) -> None:
        for entity_id in message["target"]["entity_id"]:
            state = next(s for s in fake.data["states"] if s["entity_id"] == entity_id)
            new = {**state, "state": "closed", "attributes": {**state["attributes"]}}
            new["attributes"]["current_position"] = 0
            await fake.send_event(
                "state_changed", {"entity_id": entity_id, "old_state": state, "new_state": new}
            )

    return react


async def test_chat_execute_is_for_home_assistant_only() -> None:
    with pytest.raises(ConfigError, match="--execute"):
        await cli._chat(
            Settings(), chat_args(execute=True), client=FakeClaude(), read_line=scripted([])
        )


async def test_chat_execute_asks_before_connecting_for_real(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    read = scripted(["n"])
    args = chat_args(sample_house=False, execute=True)

    assert await cli._chat(settings_for(fake_ha), args, client=FakeClaude(), read_line=read) == 1

    out = capsys.readouterr().out
    assert "will really run on Home Assistant 2026.11.0" in out
    assert "Continue? (y/N) n" in out
    assert "All right, I won't connect." in out
    assert fake_ha.commands("call_service") == []


async def test_chat_execute_runs_verifies_and_logs(
    fake_ha: FakeHomeAssistant, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.on_service = closing_reaction(fake_ha)
    settings = replace(settings_for(fake_ha), audit_path=tmp_path / "audit.jsonl")
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"])))
    )
    read = scripted(["y", "chiudi la tapparella della cucina", "sì", "/quit"])

    await cli._chat(
        settings, chat_args(sample_house=False, execute=True), client=claude, read_line=read
    )

    out = capsys.readouterr().out
    assert "confirmed actions really run" in out
    assert f"Audit log: {tmp_path / 'audit.jsonl'}" in out
    assert "bartimaeus> Fatto: ho chiuso Tapparella cucina." in out
    assert "cover.tapparella_cucina: open → closed (done)" in out
    [call] = fake_ha.commands("call_service")
    assert (call["domain"], call["service"]) == ("cover", "close_cover")

    assert await cli._log(settings, argparse.Namespace(last=1)) == 0
    shown = capsys.readouterr().out
    assert "[adult] «sì» → executed" in shown
    assert "plan: cover.close_cover → cover.tapparella_cucina" in shown
    assert "cover.tapparella_cucina: open → closed (done)" in shown
    assert "chiudi la tapparella" not in shown  # only the last sentence


async def test_log_when_empty_or_turned_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(last=10)
    await cli._log(Settings(audit_path=tmp_path / "empty.jsonl"), args)
    await cli._log(Settings(audit_path=None), args)
    out = capsys.readouterr().out
    assert "is empty" in out
    assert "turned off" in out


async def test_chat_uses_the_fast_lane_of_home_assistant(
    fake_ha: FakeHomeAssistant, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.on_service = closing_reaction(fake_ha)
    fake_ha.recognitions["chiudi la tapparella della cucina"] = CLOSE_KITCHEN_SHUTTER
    settings = replace(settings_for(fake_ha), audit_path=tmp_path / "audit.jsonl")
    claude = FakeClaude()  # it would fail if it were called
    read = scripted(["y", "chiudi la tapparella della cucina", "sì", "/quit"])

    await cli._chat(
        settings, chat_args(sample_house=False, execute=True), client=claude, read_line=read
    )

    out = capsys.readouterr().out
    assert "fast lane: used (HassTurnOff, " in out
    assert "bartimaeus> Fatto: ho chiuso Tapparella cucina." in out
    assert claude.requests == []
    [recognize] = recognized_sentences(fake_ha)
    assert recognize["language"] == "it"
    [call] = fake_ha.commands("call_service")
    assert (call["domain"], call["service"]) == ("cover", "close_cover")

    assert await cli._log(settings, argparse.Namespace(last=2)) == 0
    shown = capsys.readouterr().out
    assert "fast lane: used (HassTurnOff)" in shown


async def test_chat_warms_up_the_recognizer_at_start(fake_ha: FakeHomeAssistant) -> None:
    # On a small server Home Assistant loads the language at the first sentence,
    # and that one would go to the agent: the warm-up pays for it before.
    fake_ha.data["language"] = "en-GB"

    async def read(prompt: str) -> str:
        assert (await warmed_up(fake_ha))["language"] == "en"
        return "/quit"

    await cli._chat(
        settings_for(fake_ha),
        chat_args(sample_house=False),
        client=FakeClaude(),
        read_line=read,
    )

    assert recognized_sentences(fake_ha) == []


async def test_warm_up_stops_with_bartimaeus() -> None:
    # A Home Assistant that does not answer must not keep Bartimaeus from quitting.
    silent = StubClient()
    silent.hang = True

    async with asyncio.timeout(2):
        async with cli._warming_up(FastLane(silent, get_language("it"))):
            await asyncio.sleep(0.01)

    assert [sentences for _, sentences in silent.sent] == [
        {"sentences": [WARM_UP_SENTENCE], "language": "it"}
    ]


async def test_chat_without_the_fast_lane_asks_the_agent(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.recognitions["chiudi la tapparella della cucina"] = CLOSE_KITCHEN_SHUTTER
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"])))
    )
    read = scripted(["chiudi la tapparella della cucina", "/quit"])

    await cli._chat(
        settings_for(fake_ha),
        chat_args(sample_house=False, no_fast_lane=True),
        client=claude,
        read_line=read,
    )

    assert "Chiudo Tapparella cucina. Confermi?" in capsys.readouterr().out
    assert len(claude.requests) == 1
    assert fake_ha.commands(RECOGNIZE) == []


async def test_chat_execute_refuses_red_actions_without_a_real_second_factor(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "open_cover", ["cover.basculante_garage"])))
    )
    read = scripted(["y", "apri il garage", "/quit"])
    args = chat_args(sample_house=False, execute=True, details=False)

    await cli._chat(settings_for(fake_ha), args, client=claude, read_line=read)

    out = capsys.readouterr().out
    assert "Red actions are denied" in out
    assert "[simulated second factor]" not in out
    assert "bartimaeus> È un'azione delicata e serve il secondo fattore" in out
    assert fake_ha.commands("call_service") == []


async def test_log_survives_odd_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text('{"text": "old", "plan": {"actions": [{"domain": "light"}]}, "policy": []}\n')

    assert await cli._log(Settings(audit_path=path), argparse.Namespace(last=5)) == 0
    assert "«old»" in capsys.readouterr().out


async def test_the_terminal_second_factor_is_only_for_the_sandbox(
    fake_ha: FakeHomeAssistant,
) -> None:
    # The fake HA is on this computer, but it has no Demo integration.
    args = chat_args(sample_house=False, execute=True, terminal_second_factor=True)

    with pytest.raises(ConfigError, match="only for the sandbox"):
        await cli._chat(settings_for(fake_ha), args, client=FakeClaude(), read_line=scripted(["y"]))
    assert fake_ha.commands("call_service") == []


async def test_the_terminal_second_factor_works_on_the_sandbox(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.data["components"] = ["demo", "light", "cover"]
    args = chat_args(sample_house=False, execute=True, terminal_second_factor=True)

    await cli._chat(
        settings_for(fake_ha), args, client=FakeClaude(), read_line=scripted(["y", "/quit"])
    )

    assert "Red actions are denied" not in capsys.readouterr().out


# --- bartimaeus serve ---------------------------------------------------------------

SECRET = "a-long-random-secret-for-the-tests-only"


def serve_args(**overrides: object) -> argparse.Namespace:
    values = {
        "sample_house": True,
        "host": "127.0.0.1",
        # Any free port.
        "port": 0,
        "execute": False,
        "no_fast_lane": False,
        "confirm_timeout": 30.0,
    }
    return argparse.Namespace(**(values | overrides))


async def post(address: str, body: dict[str, Any], secret: str = SECRET) -> tuple[int, Any]:
    async with (
        aiohttp.ClientSession() as http,
        http.post(
            f"{address}/api/conversation",
            json=body,
            headers={"Authorization": f"Bearer {secret}"},
        ) as reply,
    ):
        return reply.status, await reply.json()


async def test_serve_answers_home_assistant(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    claude = FakeClaude(response(text("Ci sono 20 gradi.")))
    settings = Settings(secret=SECRET, audit_path=tmp_path / "audit.jsonl")
    replies: list[tuple[int, Any]] = []

    async def until(address: str) -> None:
        replies.append(await post(address, {"text": "che temperatura c'è?", "user_id": "x"}))
        replies.append(await post(address, {"text": "ciao"}, secret="wrong"))

    assert await cli._serve(settings, serve_args(), client=claude, until=until) == 0

    [(status, body), refused] = replies
    assert status == 200
    assert body["speech"] == "Ci sono 20 gradi."
    assert (body["outcome"], body["continue_conversation"]) == ("reply", False)
    assert refused == (401, {"error": "unauthorized"})
    out = capsys.readouterr().out
    assert "Bartimaeus, dry run: no action really runs. Red actions are denied" in out
    assert "Roles: 0 Home Assistant users in the policy, everyone else guest." in out
    assert "Listening on http://127.0.0.1:" in out
    [line] = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["role"] == "guest"


async def test_serve_follows_the_roles_the_setup_saves(tmp_path: Path) -> None:
    # The setup saves roles after the service started, and changes them on a
    # later run: the service follows, in the conversation already going too.
    claude = FakeClaude(*(response(text("Ciao.")) for _ in range(3)))
    folder = tmp_path / "config"
    settings = Settings(secret=SECRET, audit_path=tmp_path / "audit.jsonl", config_dir=folder)
    sentence = {"text": "ciao", "user_id": "u1", "conversation_id": "c1"}

    async def until(address: str) -> None:
        await post(address, sentence)
        installation.save(folder, Installation(roles={"u1": "adult"}))
        await post(address, sentence)
        (folder / installation.SETTINGS_FILE).write_text("not json", encoding="utf-8")
        await post(address, sentence)

    assert await cli._serve(settings, serve_args(), client=claude, until=until) == 0

    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    # A file that cannot be read leaves the roles read last.
    assert [json.loads(line)["role"] for line in lines] == ["guest", "adult", "adult"]


async def test_serve_with_home_assistant(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    claude = FakeClaude(response(text("Ciao.")))
    settings = replace(settings_for(fake_ha), secret=SECRET)
    replies: list[tuple[int, Any]] = []

    async def until(address: str) -> None:
        replies.append(await post(address, {"text": "ciao", "language": "it"}))

    args = serve_args(sample_house=False, no_fast_lane=True)
    assert await cli._serve(settings, args, client=claude, until=until) == 0

    assert replies[0][1]["speech"] == "Ciao."
    out = capsys.readouterr().out
    assert f"Home Assistant {fake_ha.version}" in out
    assert "language Italian unless Assist asks for another" in out
    assert fake_ha.commands(RECOGNIZE) == []


async def test_serve_warms_up_the_recognizer_at_start(fake_ha: FakeHomeAssistant) -> None:
    settings = replace(settings_for(fake_ha), secret=SECRET)
    warm_up: list[dict[str, Any]] = []

    async def until(address: str) -> None:
        warm_up.append(await warmed_up(fake_ha))

    args = serve_args(sample_house=False)
    assert await cli._serve(settings, args, client=FakeClaude(), until=until) == 0

    assert warm_up[0]["language"] == "it"


async def wait_until(condition: Any, seconds: float = 3.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


async def test_serve_waits_for_home_assistant_at_start(
    fake_ha: FakeHomeAssistant,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "RECONNECT_DELAYS", (0.05,))
    settings = replace(settings_for(fake_ha), secret=SECRET)
    fake_ha.refuse = True
    asyncio.get_running_loop().call_later(0.12, setattr, fake_ha, "refuse", False)

    async def until(address: str) -> None:
        pass

    args = serve_args(sample_house=False, no_fast_lane=True)
    assert await cli._serve(settings, args, client=FakeClaude(), until=until) == 0

    assert "Home Assistant does not answer at" in capsys.readouterr().err


async def test_serve_connects_again_when_home_assistant_restarts(
    fake_ha: FakeHomeAssistant,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "RECONNECT_DELAYS", (0.02,))
    claude = FakeClaude(response(text("Ciao.")))
    settings = replace(settings_for(fake_ha), secret=SECRET)
    replies: list[dict[str, Any]] = []

    async def until(address: str) -> None:
        fake_ha.refuse = True
        await fake_ha.disconnect_all()
        # "Grazie" needs no agent: asked until Bartimaeus notices it is cut off.
        for _ in range(300):
            _, away = await post(address, {"text": "grazie", "language": "it"})
            if away["outcome"] == "error":
                break
            await asyncio.sleep(0.01)
        replies.append(away)
        loads = len(fake_ha.commands("get_states"))
        fake_ha.refuse = False
        await wait_until(lambda: len(fake_ha.commands("get_states")) > loads)
        replies.append((await post(address, {"text": "ciao", "language": "it"}))[1])

    args = serve_args(sample_house=False, no_fast_lane=True)
    assert await cli._serve(settings, args, client=claude, until=until) == 0

    away, back = replies
    assert away["speech"] == get_language("it").unavailable
    assert back["speech"] == "Ciao."
    err = capsys.readouterr().err
    assert "Connection with Home Assistant lost" in err
    assert "Connected to Home Assistant again" in err


async def test_serve_stops_when_home_assistant_rejects_the_token(
    fake_ha: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "RECONNECT_DELAYS", (0.02,))
    settings = replace(settings_for(fake_ha), secret=SECRET)

    async def revoke() -> None:
        await wait_until(lambda: fake_ha.commands("get_states"))
        monkeypatch.setattr("tests.fake_ha.TOKEN", "another-token")
        await fake_ha.disconnect_all()

    revoking = asyncio.create_task(revoke())
    args = serve_args(sample_house=False, no_fast_lane=True)
    with pytest.raises(HAAuthError):
        await asyncio.wait_for(cli._serve(settings, args, client=FakeClaude()), 5)
    await revoking


async def test_serve_needs_the_secret() -> None:
    with pytest.raises(ConfigError, match="BARTIMAEUS_SECRET missing"):
        await cli._serve(Settings(), serve_args(), client=FakeClaude())


async def test_serve_execute_is_for_home_assistant() -> None:
    with pytest.raises(ConfigError, match="--execute is for Home Assistant"):
        await cli._serve(Settings(secret=SECRET), serve_args(execute=True), client=FakeClaude())


async def test_serve_reports_a_busy_port() -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        with pytest.raises(ConfigError, match=f"Cannot listen on 127.0.0.1:{port}"):
            await cli._serve(
                Settings(secret=SECRET, audit_path=None),
                serve_args(port=port),
                client=FakeClaude(),
            )
