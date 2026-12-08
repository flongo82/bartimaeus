import json
import stat
from datetime import datetime
from pathlib import Path

import pytest

from bartimaeus.agent import AgentError, AgentReply, Usage
from bartimaeus.audit import AuditLog
from bartimaeus.dialog import Brain, Session
from bartimaeus.execution import SimulatedExecutor
from bartimaeus.ha.catalog import Catalog
from bartimaeus.policy import load_policy
from tests.test_dialog import CLOSE_KITCHEN, Clock, StubAgent

NOON = datetime(2026, 12, 7, 12, 0)


class FailingAgent(StubAgent):
    async def respond(self, *args: object, **kwargs: object) -> AgentReply:
        raise AgentError("rete assente")


def brain_for(catalog: Catalog, agent: StubAgent, log: AuditLog) -> Brain:
    agent.model = "claude-haiku-5-5"  # type: ignore[attr-defined]
    return Brain(
        agent,  # type: ignore[arg-type]
        lambda: catalog,
        load_policy(),
        SimulatedExecutor(lambda: catalog),
        clock=Clock(),
        wall_clock=lambda: NOON,
        audit=log,
    )


async def test_every_turn_is_logged(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "stato" / "registro.jsonl")
    usage = Usage(input_tokens=100, output_tokens=20, calls=1)
    agent = StubAgent(AgentReply(plan=CLOSE_KITCHEN, usage=usage, elapsed=1.234))
    brain = brain_for(catalog, agent, log)
    session = Session(role="adulto", area="cucina")

    await brain.handle(session, "chiudi la tapparella")
    await brain.handle(session, "sì")

    asked, confirmed = list(log.read())
    assert asked["sessione"] == confirmed["sessione"] == session.id
    assert asked["ora"] == NOON.astimezone().isoformat(timespec="seconds")
    assert (asked["ruolo"], asked["stanza"], asked["frase"]) == (
        "adulto",
        "cucina",
        "chiudi la tapparella",
    )
    assert (asked["tipo"], asked["esito"]) == ("comando", "conferma")
    assert asked["piano"]["azioni"] == [
        {
            "dominio": "cover",
            "servizio": "close_cover",
            "entita": ["cover.tapparella_cucina"],
            "parametri": {},
        }
    ]
    assert asked["policy"]["rischio"] == "giallo"
    assert asked["agente"]["modello"] == "claude-haiku-5-5"
    assert asked["agente"]["secondi"] == 1.23
    assert asked["agente"]["token"]["input"] == 100
    assert "esecuzione" not in asked

    assert (confirmed["tipo"], confirmed["esito"]) == ("conferma", "eseguito")
    assert confirmed["esecuzione"] == {
        "prova": True,
        "errore": None,
        "entita": [
            {
                "entita": "cover.tapparella_cucina",
                "prima": "open",
                "dopo": "closed",
                "verifica": "fatto",
            }
        ],
    }
    assert "agente" not in confirmed


async def test_the_log_is_private(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "stato" / "registro.jsonl")
    brain = brain_for(catalog, StubAgent(AgentReply(text="Ciao")), log)

    await brain.handle(Session(), "ciao")

    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(log.path.parent.stat().st_mode) == 0o700


async def test_errors_are_logged_and_raised(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "registro.jsonl")
    brain = brain_for(catalog, FailingAgent(), log)

    with pytest.raises(AgentError):
        await brain.handle(Session(), "accendi la luce")

    [entry] = log.read()
    assert entry["esito"] == "errore"
    assert entry["errore"] == "AgentError: rete assente"


async def test_a_broken_log_does_not_stop_bartimaeus(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path)  # una cartella: non si può scrivere
    brain = brain_for(catalog, StubAgent(AgentReply(text="Ciao")), log)

    turn = await brain.handle(Session(), "ciao")

    assert turn.speech == "Ciao"


def test_unreadable_lines_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "registro.jsonl"
    path.write_text('{"frase": "uno"}\nnon json\n' + json.dumps({"frase": "due"}) + "\n")
    assert [e["frase"] for e in AuditLog(path).read()] == ["uno", "due"]
    assert list(AuditLog(tmp_path / "manca.jsonl").read()) == []


async def test_bad_bytes_from_the_terminal_do_not_crash(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "registro.jsonl")
    brain = brain_for(catalog, StubAgent(AgentReply(text="Ciao")), log)

    turn = await brain.handle(Session(), "ciao\udcff")

    assert turn.speech == "Ciao"
    [entry] = log.read()
    assert entry["frase"].startswith("ciao")


def test_an_existing_log_becomes_private(tmp_path: Path) -> None:
    path = tmp_path / "registro.jsonl"
    path.write_text("")
    path.chmod(0o644)

    AuditLog(path).write({"frase": "ciao"})

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_lines_that_are_not_entries_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "registro.jsonl"
    path.write_bytes(b'[1, 2]\n"testo"\n{"frase": "ok \xff"}\n')
    assert [e["frase"] for e in AuditLog(path).read()] == ["ok �"]
