"""What the audit log says about a house: `bartimaeus report`.

The eval set measures Bartimaeus on the sample house. This measures it where
it lives, from what really happened: how many commands the fast lane took
and how fast, how long the agent took and what it cost, which names were put
right, and how many confirmations the user refused. Nothing is sent
anywhere: it only reads the log.
"""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# Outcomes of an answer to a confirmation that ran the plan.
_RAN = frozenset({"executed", "partial", "failed"})
# How many of the commonest items to show.
TOP = 5


@dataclass
class Report:
    sentences: int = 0
    first: str | None = None
    last: str | None = None
    errors: int = 0
    undos: int = 0
    commands: int = 0
    # Commands the fast lane took, with its seconds; and why it left the others.
    fast_lane: list[float] = field(default_factory=list)
    fast_lane_reasons: Counter[str] = field(default_factory=Counter)
    # Commands the agent answered, with its seconds and cost.
    agent: list[float] = field(default_factory=list)
    agent_cost: float = 0.0
    # What happened to the commands: executed, confirm, denied, reply...
    outcomes: Counter[str] = field(default_factory=Counter)
    # Answers to a confirmation, by where the plan came from (fast_lane, agent...).
    confirmed: Counter[str] = field(default_factory=Counter)
    refused: Counter[str] = field(default_factory=Counter)
    # Names put right: guessed by the lane, learned from the house, read by the agent.
    guessed: Counter[tuple[str, str]] = field(default_factory=Counter)
    learned: Counter[tuple[str, str]] = field(default_factory=Counter)
    heard_as: Counter[tuple[str, str]] = field(default_factory=Counter)


def build_report(entries: Iterable[Mapping[str, Any]], since: datetime | None = None) -> Report:
    """The report of the log's lines, from `since` on if given."""
    report = Report()
    for entry in entries:
        at = str(entry.get("time") or "")
        if since is not None and not _after(at, since):
            continue
        report.sentences += 1
        report.first = report.first or at
        report.last = at or report.last
        if entry.get("outcome") == "error":
            report.errors += 1
            continue
        kind = entry.get("kind")
        if kind == "undo":
            report.undos += 1
        elif kind == "confirmation":
            source = str((entry.get("plan") or {}).get("source") or "unknown")
            if entry.get("outcome") in _RAN:
                report.confirmed[source] += 1
            elif entry.get("outcome") == "cancelled":
                report.refused[source] += 1
        elif kind == "command":
            _command(report, entry)
    return report


def _command(report: Report, entry: Mapping[str, Any]) -> None:
    report.commands += 1
    report.outcomes[str(entry.get("outcome"))] += 1
    fast = entry.get("fast_lane") or {}
    if fast.get("used"):
        report.fast_lane.append(float(fast.get("seconds") or 0))
    elif fast.get("reason"):
        # "only partly recognized (name='x')" counts with the others like it.
        report.fast_lane_reasons[str(fast["reason"]).split(" (")[0]] += 1
    for pair in fast.get("corrections") or ():
        report.guessed[(str(pair[0]), str(pair[1]))] += 1
    for pair in fast.get("learned") or ():
        report.learned[(str(pair[0]), str(pair[1]))] += 1
    for pair in (entry.get("plan") or {}).get("heard_as") or ():
        report.heard_as[(str(pair[0]), str(pair[1]))] += 1
    agent = entry.get("agent")
    if agent:
        report.agent.append(float(agent.get("seconds") or 0))
        report.agent_cost += float(agent.get("cost") or 0)


def _after(at: str, since: datetime) -> bool:
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        return False
    if when.tzinfo is not None and since.tzinfo is None:
        since = since.astimezone()
    elif when.tzinfo is None and since.tzinfo is not None:
        when = when.astimezone()
    return when >= since


def format_report(report: Report) -> str:
    if not report.sentences:
        return "No sentences in the audit log for this period."
    lines = [
        f"{report.sentences} sentences, from {report.first} to {report.last}: "
        f"{report.commands} commands, "
        f"{sum(report.confirmed.values()) + sum(report.refused.values())} answers "
        f"to a confirmation, {report.undos} undo, {report.errors} errors.",
        "",
        "Commands",
    ]
    if report.commands:
        lines.append(
            f"  fast lane: {_share(len(report.fast_lane), report.commands)}"
            + (f", {_times(report.fast_lane)}" if report.fast_lane else "")
        )
        agent = f"  agent: {_share(len(report.agent), report.commands)}"
        if report.agent:
            agent += f", {_times(report.agent)}, {_dollars(report.agent_cost)} in all"
        lines.append(agent)
        outcomes = ", ".join(f"{name} {count}" for name, count in report.outcomes.most_common())
        lines.append(f"  outcomes: {outcomes}")
    if report.fast_lane_reasons:
        lines += ["", "Why the fast lane left a command to the agent"]
        lines += [
            f"  {count} × {reason}" for reason, count in report.fast_lane_reasons.most_common(TOP)
        ]
    answered = report.confirmed + report.refused
    if answered:
        lines += ["", "Confirmations"]
        for source, total in answered.most_common():
            refused = report.refused[source]
            lines.append(f"  plans of the {source.replace('_', ' ')}: {refused} refused of {total}")
    for title, pairs in (
        ("Names the fast lane guessed (asked)", report.guessed),
        ("Names put right from the house memory (not asked)", report.learned),
        ("Names the agent read another way", report.heard_as),
    ):
        if pairs:
            lines += ["", title]
            lines += [
                f"  {count} × “{heard}” as “{meant}”"
                for (heard, meant), count in pairs.most_common(TOP)
            ]
    return "\n".join(lines)


def _dollars(cost: float) -> str:
    return f"${cost:.2f}" if cost >= 1 else f"${cost:.4f}"


def _share(count: int, total: int) -> str:
    return f"{count} ({count / total:.0%})"


def _times(seconds: list[float]) -> str:
    ordered = sorted(seconds)
    slowest = ordered[max(0, round(0.9 * len(ordered)) - 1)]
    return f"median {statistics.median(ordered):.2f} s, 9 in 10 within {slowest:.2f} s"
