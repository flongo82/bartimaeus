"""The audit log: one private JSON line per sentence."""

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
from bartimaeus.languages import get_language
from bartimaeus.policy import load_policy
from tests.test_dialog import CLOSE_KITCHEN, Clock, StubAgent

IT = get_language("it")
NOON = datetime(2026, 12, 7, 12, 0)


class FailingAgent(StubAgent):
    async def respond(self, *args: object, **kwargs: object) -> AgentReply:
        raise AgentError("network down")


def brain_for(catalog: Catalog, agent: StubAgent, log: AuditLog) -> Brain:
    agent.model = "claude-haiku-5-5"  # type: ignore[attr-defined]
    return Brain(
        agent,  # type: ignore[arg-type]
        lambda: catalog,
        load_policy(),
        SimulatedExecutor(lambda: catalog),
        language=IT,
        clock=Clock(),
        wall_clock=lambda: NOON,
        audit=log,
    )


async def test_every_turn_is_logged(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "state" / "audit.jsonl")
    usage = Usage(input_tokens=100, output_tokens=20, calls=1)
    agent = StubAgent(AgentReply(plan=CLOSE_KITCHEN, usage=usage, elapsed=1.234))
    brain = brain_for(catalog, agent, log)
    session = Session(role="adult", area="cucina")

    await brain.handle(session, "chiudi la tapparella")
    await brain.handle(session, "sì")

    asked, confirmed = list(log.read())
    assert asked["session"] == confirmed["session"] == session.id
    assert asked["time"] == NOON.astimezone().isoformat(timespec="seconds")
    assert (asked["role"], asked["area"], asked["language"], asked["text"]) == (
        "adult",
        "cucina",
        "it",
        "chiudi la tapparella",
    )
    assert (asked["kind"], asked["outcome"]) == ("command", "confirm")
    assert asked["speech"] == "Chiudo Tapparella cucina. Confermi?"
    assert asked["plan"] == {
        "source": "agent",
        "actions": [
            {
                "domain": "cover",
                "service": "close_cover",
                "entity_ids": ["cover.tapparella_cucina"],
                "data": {},
            }
        ],
        "assumptions": [],
    }
    assert asked["policy"]["decision"] == "confirm"
    assert asked["policy"]["risk"] == "yellow"
    assert asked["agent"]["model"] == "claude-haiku-5-5"
    assert asked["agent"]["seconds"] == 1.23
    assert asked["agent"]["tokens"]["input"] == 100
    assert "execution" not in asked

    assert (confirmed["kind"], confirmed["outcome"]) == ("confirmation", "executed")
    assert confirmed["execution"] == {
        "dry_run": True,
        "error": None,
        "entities": [
            {
                "entity_id": "cover.tapparella_cucina",
                "before": "open",
                "after": "closed",
                "status": "done",
            }
        ],
    }
    assert "agent" not in confirmed


async def test_the_log_is_private(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "state" / "audit.jsonl")
    brain = brain_for(catalog, StubAgent(AgentReply(text="Ciao")), log)

    await brain.handle(Session(), "ciao")

    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(log.path.parent.stat().st_mode) == 0o700


async def test_errors_are_logged_and_raised(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    brain = brain_for(catalog, FailingAgent(), log)

    with pytest.raises(AgentError):
        await brain.handle(Session(), "accendi la luce")

    [entry] = log.read()
    assert entry["outcome"] == "error"
    assert entry["error"] == "AgentError: network down"
    assert (entry["text"], entry["language"]) == ("accendi la luce", "it")
    assert "kind" not in entry


async def test_an_undo_is_logged_as_such(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    brain = brain_for(catalog, StubAgent(AgentReply(plan=CLOSE_KITCHEN)), log)
    session = Session(role="adult")

    for text in ("chiudi la tapparella", "sì", "annulla", "no"):
        await brain.handle(session, text)

    *_, undo, cancelled = log.read()
    assert (undo["kind"], undo["outcome"]) == ("undo", "confirm")
    assert undo["plan"]["source"] == "undo"
    assert undo["plan"]["actions"][0]["data"] == {"position": 80}
    assert (cancelled["kind"], cancelled["outcome"]) == ("confirmation", "cancelled")


async def test_a_broken_log_does_not_stop_bartimaeus(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path)  # a directory: it cannot be written
    brain = brain_for(catalog, StubAgent(AgentReply(text="Ciao")), log)

    turn = await brain.handle(Session(), "ciao")

    assert turn.speech == "Ciao"


def test_unreadable_lines_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text('{"text": "one"}\nnot json\n' + json.dumps({"text": "two"}) + "\n")
    assert [e["text"] for e in AuditLog(path).read()] == ["one", "two"]
    assert list(AuditLog(tmp_path / "missing.jsonl").read()) == []


async def test_bad_bytes_from_the_terminal_do_not_crash(catalog: Catalog, tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    brain = brain_for(catalog, StubAgent(AgentReply(text="Ciao")), log)

    turn = await brain.handle(Session(), "ciao\udcff")

    assert turn.speech == "Ciao"
    [entry] = log.read()
    assert entry["text"].startswith("ciao")


def test_an_existing_log_becomes_private(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("")
    path.chmod(0o644)

    AuditLog(path).write({"text": "ciao"})

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_lines_that_are_not_entries_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_bytes(b'[1, 2]\n"text"\n{"text": "ok \xff"}\n')
    assert [e["text"] for e in AuditLog(path).read()] == ["ok �"]
