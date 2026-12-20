"""`bartimaeus report`: what the audit log says about a house."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from bartimaeus import cli
from bartimaeus.config import Settings
from bartimaeus.report import build_report, format_report


def command(at: str, *, fast: dict[str, Any] | None = None, **entry: Any) -> dict[str, Any]:
    return {"time": at, "kind": "command", "outcome": "confirm", "fast_lane": fast, **entry}


LOG = [
    command(
        "2026-12-17T21:35:47+01:00",
        fast={"used": True, "seconds": 0.1, "corrections": [["serande", "serrande"]]},
        plan={"source": "fast_lane"},
    ),
    command(
        "2026-12-17T21:36:10+01:00",
        fast={"used": False, "reason": "only partly recognized (name='sera in')", "seconds": 0.2},
        plan={"source": "agent", "heard_as": [["sera in", "serranda"]]},
        agent={"seconds": 2.5, "cost": 0.0004},
    ),
    command(
        "2026-12-17T21:37:00+01:00",
        fast={"used": False, "reason": "only partly recognized (area='x')", "seconds": 0.1},
        outcome="reply",
        agent={"seconds": 1.5, "cost": 0.0002},
    ),
    command(
        "2026-12-17T21:38:00+01:00",
        fast={"used": True, "seconds": 0.05, "learned": [["se renda", "serranda"]]},
        outcome="executed",
    ),
    {"time": "2026-12-17T21:38:05+01:00", "kind": "confirmation", "outcome": "executed",
     "plan": {"source": "fast_lane"}},
    {"time": "2026-12-17T21:38:30+01:00", "kind": "confirmation", "outcome": "cancelled",
     "plan": {"source": "agent"}},
    {"time": "2026-12-17T21:39:00+01:00", "kind": "undo", "outcome": "confirm"},
    {"time": "2026-12-17T21:40:00+01:00", "outcome": "error", "error": "HA unreachable"},
]  # fmt: skip


def test_the_log_counted() -> None:
    report = build_report(LOG)

    assert report.sentences == 8
    assert (report.commands, report.undos, report.errors) == (4, 1, 1)
    assert report.fast_lane == [0.1, 0.05]
    assert report.agent == [2.5, 1.5]
    assert report.agent_cost == pytest.approx(0.0006)
    # The same reason with other details counts once.
    assert report.fast_lane_reasons == {"only partly recognized": 2}
    assert report.confirmed == {"fast_lane": 1}
    assert report.refused == {"agent": 1}
    assert report.guessed == {("serande", "serrande"): 1}
    assert report.learned == {("se renda", "serranda"): 1}
    assert report.heard_as == {("sera in", "serranda"): 1}


def test_the_report_in_words() -> None:
    text = format_report(build_report(LOG))

    assert text.startswith(
        "8 sentences, from 2026-12-17T21:35:47+01:00 to 2026-12-17T21:40:00+01:00: "
        "4 commands, 2 answers to a confirmation, 1 undo, 1 errors."
    )
    assert "  fast lane: 2 (50%), median 0.08 s, 9 in 10 within 0.10 s" in text
    assert "  agent: 2 (50%), median 2.00 s, 9 in 10 within 2.50 s, $0.0006 in all" in text
    assert "  2 × only partly recognized" in text
    assert "  plans of the agent: 1 refused of 1" in text
    assert "  plans of the fast lane: 0 refused of 1" in text
    assert "  1 × “se renda” as “serranda”" in text


def test_only_the_last_days() -> None:
    since = datetime.fromisoformat("2026-12-17T21:38:00+01:00")
    report = build_report(LOG, since)
    assert report.sentences == 5
    assert report.commands == 1


def test_nothing_to_report() -> None:
    assert format_report(build_report([])) == "No sentences in the audit log for this period."


async def test_the_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("".join(json.dumps(entry) + "\n" for entry in LOG))

    assert await cli._report(Settings(audit_path=path), argparse.Namespace(days=None)) == 0
    assert "4 commands" in capsys.readouterr().out

    await cli._report(Settings(audit_path=None), argparse.Namespace(days=7))
    assert "turned off" in capsys.readouterr().out
