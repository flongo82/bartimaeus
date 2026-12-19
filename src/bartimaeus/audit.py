"""Audit log: one JSON line per sentence, with plan, policy decision and outcome.

It stays in the house, in a file only its owner can read. It is for
debugging, for improving the prompt and as a safety trail: who asked for
what, what the policy decided and why, what ran and with what effect on
each entity (state before and after).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bartimaeus.dialog import Session, Turn

_LOGGER = logging.getLogger(__name__)


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, entry: Mapping[str, Any]) -> None:
        """Append a line. An error goes to the log and does not stop Bartimaeus: by
        the time it is written, the action has already run."""
        try:
            line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            # Even a file created earlier, with other permissions, stays the owner's only.
            os.fchmod(fd, 0o600)
            # Text that cannot be encoded (e.g. bad bytes from the terminal): written as \\u....
            with os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace") as file:
                file.write(line)
        except Exception:
            _LOGGER.exception("Cannot write to the audit log %s", self.path)

    def read(self) -> Iterator[dict[str, Any]]:
        """The log's lines, oldest first; unreadable ones are skipped."""
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8", errors="replace") as file:
            for line in file:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    yield entry


# Parameters whose value is a secret (an alarm or lock code): never written.
SECRET_PARAMETERS = frozenset({"code", "pin", "password", "passcode"})
_MASK = "***"


def _secrets(turn: Turn | None) -> list[str]:
    """The secret values in the turn's plan, longest first (see `_mask`)."""
    if turn is None or turn.plan is None:
        return []
    values = {
        str(value)
        for action in turn.plan.actions
        for name, value in action.data.items()
        if name in SECRET_PARAMETERS and str(value)
    }
    return sorted(values, key=len, reverse=True)


def _mask(text: str, secrets: list[str]) -> str:
    """The text with the secrets hidden: a code said aloud stays out of the log too."""
    for secret in secrets:
        text = text.replace(secret, _MASK)
    return text


def turn_entry(
    session: Session,
    text: str,
    turn: Turn | None,
    *,
    at: datetime,
    language: str | None = None,
    model: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """The audit log line for a sentence; `turn` is None if the sentence ended in an error.

    Secret parameters (`SECRET_PARAMETERS`) are masked, in the plan and
    wherever their value appears in the text.
    """
    secrets = _secrets(turn)
    text = _mask(text, secrets)
    entry: dict[str, Any] = {
        "time": at.isoformat(timespec="seconds"),
        "session": session.id,
        "role": session.role,
        "area": session.area,
        "language": language,
        "text": text,
    }
    if turn is None:
        entry["outcome"] = "error"
        entry["error"] = error
        return entry
    entry["kind"] = turn.kind
    entry["outcome"] = turn.outcome
    entry["speech"] = _mask(turn.speech, secrets)
    if turn.plan is not None:
        entry["plan"] = {
            "source": turn.plan.source,
            "actions": [
                {
                    "domain": a.domain,
                    "service": a.service,
                    "entity_ids": list(a.entity_ids),
                    "data": {
                        name: _MASK if name in SECRET_PARAMETERS else value
                        for name, value in a.data.items()
                    },
                }
                for a in turn.plan.actions
            ],
            "assumptions": [_mask(item, secrets) for item in turn.plan.assumptions],
            **(
                {"heard_as": [list(pair) for pair in turn.plan.heard_as]}
                if turn.plan.heard_as
                else {}
            ),
        }
    if turn.decision is not None:
        entry["policy"] = {
            "decision": turn.decision.outcome.value,
            "risk": turn.decision.risk.label,
            "reasons": list(turn.decision.reasons),
        }
    if turn.second_factor is not None:
        entry["second_factor"] = turn.second_factor
    if turn.report is not None:
        entry["execution"] = {
            "dry_run": turn.report.dry_run,
            "error": turn.report.error,
            "entities": [
                {
                    "entity_id": r.entity_id,
                    "before": r.before,
                    "after": r.after,
                    "status": r.status,
                }
                for r in turn.report.results
            ],
            # Action by action, in order: what HA answered and what was seen.
            "steps": [
                {
                    "service": f"{step.action.domain}.{step.action.service}",
                    "statuses": dict(step.statuses),
                    "error": step.error,
                }
                for step in turn.report.steps
            ],
        }
    if turn.fast_lane is not None:
        fast = turn.fast_lane
        entry["fast_lane"] = {
            "used": fast.plan is not None,
            "intent": fast.intent,
            "reason": fast.reason or None,
            "seconds": round(fast.elapsed, 3),
        }
        if fast.corrections:
            entry["fast_lane"]["corrections"] = [list(pair) for pair in fast.corrections]
        if fast.asked_as:
            entry["fast_lane"]["asked_as"] = fast.asked_as
        if fast.learned:
            entry["fast_lane"]["learned"] = [list(pair) for pair in fast.learned]
    if turn.agent is not None:
        usage = turn.agent.usage
        entry["agent"] = {
            "model": model,
            "seconds": round(turn.agent.elapsed, 2),
            "calls": usage.calls,
            "tokens": {
                "input": usage.input_tokens,
                "cache_read": usage.cache_read_tokens,
                "cache_write": usage.cache_write_tokens,
                "output": usage.output_tokens,
            },
            "cost": usage.cost(model) if model else None,
            "tools": list(turn.agent.tools),
        }
    return entry
