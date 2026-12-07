import argparse
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from bartimaeus import cli
from bartimaeus.config import Settings
from tests.fake_claude import FakeClaude, action, propose, response, text
from tests.fake_ha import TOKEN, FakeHomeAssistant


def settings_for(fake: FakeHomeAssistant) -> Settings:
    return Settings(ha_url=fake.base_url, ha_token=TOKEN, exposure="assist")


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
    monkeypatch.chdir(tmp_path)  # nessun .env da trovare
    monkeypatch.delenv("HA_URL", raising=False)
    monkeypatch.delenv("HA_TOKEN", raising=False)

    assert cli.main(["catalogo"]) == 1
    err = capsys.readouterr().err
    assert "HA_URL" in err
    assert "--casa-di-prova" in err


async def test_catalogo_from_home_assistant(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(casa_di_prova=False)
    assert await cli._catalogo(settings_for(fake_ha), args) == 0

    out = capsys.readouterr().out
    host = urlsplit(fake_ha.base_url).netloc
    assert out.startswith(
        f"Home Assistant 2026.11.0 ({host}): 13 entità (esposte ad Assist), 7 stanze, 2 piani"
    )
    assert "## Soggiorno (alias: salotto)" in out


async def test_catalogo_from_sample_house(capsys: pytest.CaptureFixture[str]) -> None:
    assert await cli._catalogo(Settings(), argparse.Namespace(casa_di_prova=True)) == 0
    assert capsys.readouterr().out.startswith("Casa di prova: 13 entità")


async def test_cerca_prints_matches_with_state(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(casa_di_prova=False, testo="tapparelle", area="salotto", dominio=None)
    assert await cli._cerca(settings_for(fake_ha), args) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("- cover.tapparella_soggiorno | Tapparella soggiorno")
    assert lines[0].endswith("| stanza: Soggiorno | stato: open")


async def test_cerca_unknown_area(capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(casa_di_prova=True, testo="luci", area="cantina", dominio=None)
    assert await cli._cerca(Settings(), args) == 1
    assert "cantina" in capsys.readouterr().out


def chat_args(**overrides: object) -> argparse.Namespace:
    values = {
        "casa_di_prova": True,
        "ruolo": "adulto",
        "stanza": None,
        "dettagli": True,
        "attesa_conferma": 120.0,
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
    read = scripted(["abbassa tutte le tapparelle", "sì", "/esci"])

    assert await cli._chat(Settings(), chat_args(), client=claude, read_line=read) == 0

    out = capsys.readouterr().out
    assert "modalità prova" in out
    assert (
        "bartimaeus> Chiudo Tapparella soggiorno, Tapparella cucina, Tapparella camera "
        "e Tapparella cameretta. Confermi?"
    ) in out
    assert "policy: conferma, rischio giallo" in out
    assert "bartimaeus> Fatto: ho chiuso Tapparella soggiorno" in out
    assert "1 chiamata;" in out
    assert "; costo $" in out
    assert "esecuzione: solo prova, nessuna azione reale" in out


async def test_chat_second_factor_is_simulated_on_the_terminal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "open_cover", ["cover.basculante_garage"])))
    )
    read = scripted(["apri il garage", "sì", "n"])

    await cli._chat(Settings(), chat_args(dettagli=False), client=claude, read_line=read)

    out = capsys.readouterr().out
    assert "[secondo fattore simulato]" in out
    assert "bartimaeus> Il secondo fattore non è stato confermato, quindi non lo faccio." in out


async def test_chat_as_guest_and_new_conversation(capsys: pytest.CaptureFixture[str]) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"]))),
        response(text("Ciao!")),
    )
    read = scripted(["chiudi la tapparella", "/nuova", "ciao"])

    await cli._chat(
        Settings(), chat_args(ruolo="ospite", dettagli=False), client=claude, read_line=read
    )

    out = capsys.readouterr().out
    assert "ruolo ospite" in out
    assert "bartimaeus> Non posso farlo: il ruolo 'ospite'" in out
    assert "(nuova conversazione)" in out
    # La nuova conversazione riparte da zero.
    assert len(claude.requests[1]["messages"]) == 1


async def test_chat_confirmation_wait_is_configurable(capsys: pytest.CaptureFixture[str]) -> None:
    claude = FakeClaude(response(propose(action("light", "turn_on", ["light.cucina"]))))
    read = scripted(["accendi la luce della cucina", "sì"])

    await cli._chat(
        Settings(), chat_args(dettagli=False, attesa_conferma=0), client=claude, read_line=read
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

    await cli._chat(Settings(), chat_args(dettagli=False), client=claude, read_line=read)

    later = claude.requests[1]["messages"][-1]["content"]
    states = next(b["text"] for b in later if b.get("text", "").startswith("(Stato"))
    assert "- cover.tapparella_cucina: closed (posizione 0%)" in states
    assert "(prova: nessuna azione eseguita davvero)" in capsys.readouterr().out
