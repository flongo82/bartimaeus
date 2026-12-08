import argparse
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from bartimaeus import cli
from bartimaeus.config import ConfigError, Settings
from bartimaeus.policy import default_policy_text
from tests.fake_claude import FakeClaude, action, propose, response, text
from tests.fake_ha import TOKEN, FakeHomeAssistant
from tests.test_dialog_fast_lane import CLOSE_KITCHEN_SHUTTER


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


async def test_verifica_on_the_test_house(capsys: pytest.CaptureFixture[str]) -> None:
    # 1: c'è un problema di sicurezza (la presa della caldaia è verde).
    assert await cli._verifica(Settings(), argparse.Namespace(casa_di_prova=True)) == 1

    out = capsys.readouterr().out
    assert out.startswith("Casa di prova: 13 entità visibili in 7 stanze.\n")
    assert "Per la policy (predefinita): 4 verdi, 6 gialle, 3 rosse." in out
    assert '"switch.presa_caldaia" = "giallo"' in out
    assert "«Tapparella soggiorno» (cover.tapparella_soggiorno): solo come" in out


async def test_verifica_on_home_assistant(
    fake_ha: FakeHomeAssistant, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy = tmp_path / "policy.toml"
    policy.write_text(
        default_policy_text().replace(
            '# "switch.presa_caldaia" = "rosso"', '"switch.presa_caldaia" = "rosso"'
        )
    )
    settings = replace(settings_for(fake_ha), policy_path=policy)

    assert await cli._verifica(settings, argparse.Namespace(casa_di_prova=False)) == 0

    out = capsys.readouterr().out
    assert f"Per la policy ({policy})" in out
    assert "Sicurezza" not in out
    assert "Corsia veloce (1)" in out


def chat_args(**overrides: object) -> argparse.Namespace:
    values = {
        "casa_di_prova": True,
        "ruolo": "adulto",
        "stanza": None,
        "dettagli": True,
        "attesa_conferma": 120.0,
        "senza_corsia_veloce": False,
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


# --- Esecuzione vera e registro ------------------------------------------------


def closing_reaction(fake: FakeHomeAssistant) -> Any:
    """Come HA: dopo close_cover la tapparella manda il suo nuovo stato."""

    async def react(message: dict[str, Any]) -> None:
        for entity_id in message["target"]["entity_id"]:
            state = next(s for s in fake.data["states"] if s["entity_id"] == entity_id)
            new = {**state, "state": "closed", "attributes": {**state["attributes"]}}
            new["attributes"]["current_position"] = 0
            await fake.send_event(
                "state_changed", {"entity_id": entity_id, "old_state": state, "new_state": new}
            )

    return react


async def test_chat_esegui_is_for_home_assistant_only() -> None:
    with pytest.raises(ConfigError, match="--esegui"):
        await cli._chat(
            Settings(), chat_args(esegui=True), client=FakeClaude(), read_line=scripted([])
        )


async def test_chat_esegui_asks_before_connecting_for_real(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    read = scripted(["n"])
    args = chat_args(casa_di_prova=False, esegui=True)

    assert await cli._chat(settings_for(fake_ha), args, client=FakeClaude(), read_line=read) == 1

    out = capsys.readouterr().out
    assert "verranno eseguite davvero su Home Assistant 2026.11.0" in out
    assert fake_ha.commands("call_service") == []


async def test_chat_esegui_runs_verifies_and_logs(
    fake_ha: FakeHomeAssistant, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.on_service = closing_reaction(fake_ha)
    settings = replace(settings_for(fake_ha), audit_path=tmp_path / "registro.jsonl")
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"])))
    )
    read = scripted(["s", "chiudi la tapparella della cucina", "sì", "/esci"])

    await cli._chat(
        settings, chat_args(casa_di_prova=False, esegui=True), client=claude, read_line=read
    )

    out = capsys.readouterr().out
    assert "le azioni confermate vengono eseguite davvero" in out
    assert f"Registro: {tmp_path / 'registro.jsonl'}" in out
    assert "bartimaeus> Fatto: ho chiuso Tapparella cucina." in out
    assert "cover.tapparella_cucina: open → closed (fatto)" in out
    [call] = fake_ha.commands("call_service")
    assert (call["domain"], call["service"]) == ("cover", "close_cover")

    assert await cli._registro(settings, argparse.Namespace(ultime=1)) == 0
    shown = capsys.readouterr().out
    assert "[adulto] «sì» → eseguito" in shown
    assert "piano: cover.close_cover → cover.tapparella_cucina" in shown
    assert "cover.tapparella_cucina: open → closed (fatto)" in shown
    assert "chiudi la tapparella" not in shown  # solo l'ultima frase


async def test_registro_when_empty_or_disabled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(ultime=10)
    await cli._registro(Settings(audit_path=tmp_path / "vuoto.jsonl"), args)
    await cli._registro(Settings(audit_path=None), args)
    out = capsys.readouterr().out
    assert "è vuoto" in out
    assert "disattivato" in out


async def test_chat_uses_the_fast_lane_of_home_assistant(
    fake_ha: FakeHomeAssistant, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.on_service = closing_reaction(fake_ha)
    fake_ha.recognitions["chiudi la tapparella della cucina"] = CLOSE_KITCHEN_SHUTTER
    settings = replace(settings_for(fake_ha), audit_path=tmp_path / "registro.jsonl")
    claude = FakeClaude()  # se venisse chiamato, fallirebbe
    read = scripted(["s", "chiudi la tapparella della cucina", "sì", "/esci"])

    await cli._chat(
        settings, chat_args(casa_di_prova=False, esegui=True), client=claude, read_line=read
    )

    out = capsys.readouterr().out
    assert "corsia veloce: usata (HassTurnOff, " in out
    assert "bartimaeus> Fatto: ho chiuso Tapparella cucina." in out
    assert claude.requests == []
    [call] = fake_ha.commands("call_service")
    assert (call["domain"], call["service"]) == ("cover", "close_cover")

    assert await cli._registro(settings, argparse.Namespace(ultime=2)) == 0
    shown = capsys.readouterr().out
    assert "corsia veloce: usata (HassTurnOff)" in shown


async def test_chat_without_the_fast_lane_asks_the_agent(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_ha.recognitions["chiudi la tapparella della cucina"] = CLOSE_KITCHEN_SHUTTER
    claude = FakeClaude(
        response(propose(action("cover", "close_cover", ["cover.tapparella_cucina"])))
    )
    read = scripted(["chiudi la tapparella della cucina", "/esci"])

    await cli._chat(
        settings_for(fake_ha),
        chat_args(casa_di_prova=False, senza_corsia_veloce=True),
        client=claude,
        read_line=read,
    )

    assert "Chiudo Tapparella cucina. Confermi?" in capsys.readouterr().out
    assert len(claude.requests) == 1
    assert fake_ha.commands("conversation/agent/homeassistant/debug") == []


async def test_chat_esegui_refuses_red_actions_without_a_real_second_factor(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    claude = FakeClaude(
        response(propose(action("cover", "open_cover", ["cover.basculante_garage"])))
    )
    read = scripted(["s", "apri il garage", "sì", "/esci"])
    args = chat_args(casa_di_prova=False, esegui=True, dettagli=False)

    await cli._chat(settings_for(fake_ha), args, client=claude, read_line=read)

    out = capsys.readouterr().out
    assert "Le azioni rosse sono rifiutate" in out
    assert "[secondo fattore simulato]" not in out
    assert "bartimaeus> Il secondo fattore non è ancora disponibile" in out
    assert fake_ha.commands("call_service") == []


async def test_registro_survives_odd_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "registro.jsonl"
    path.write_text(
        '{"frase": "vecchia", "piano": {"azioni": [{"dominio": "light"}]}, "policy": []}\n'
    )

    assert await cli._registro(Settings(audit_path=path), argparse.Namespace(ultime=5)) == 0
    assert "«vecchia»" in capsys.readouterr().out
