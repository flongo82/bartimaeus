"""Registro: una riga JSON per ogni frase, con piano, decisione della policy ed esito.

Resta in casa, in un file leggibile solo dal proprietario. Serve per il
debug, per migliorare il prompt e come traccia di sicurezza: chi ha chiesto
cosa, cosa ha deciso la policy e perché, cosa è stato eseguito e con quale
effetto su ogni entità (stato prima e dopo).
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
        """Aggiunge una riga. Un errore finisce nel log e non ferma Bartimaeus: quando
        si scrive, l'azione è già stata eseguita."""
        try:
            line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            # Anche un file creato prima, con altri permessi, resta solo del proprietario.
            os.fchmod(fd, 0o600)
            # Testo non codificabile (es. byte sbagliati dal terminale): scritto come \\u....
            with os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace") as file:
                file.write(line)
        except Exception:
            _LOGGER.exception("Impossibile scrivere nel registro %s", self.path)

    def read(self) -> Iterator[dict[str, Any]]:
        """Le righe del registro, dalla più vecchia; salta quelle illeggibili."""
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


def turn_entry(
    session: Session,
    text: str,
    turn: Turn | None,
    *,
    at: datetime,
    model: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """La riga del registro per una frase; `turn` è None se la frase è finita in errore."""
    entry: dict[str, Any] = {
        "ora": at.isoformat(timespec="seconds"),
        "sessione": session.id,
        "ruolo": session.role,
        "stanza": session.area,
        "frase": text,
    }
    if turn is None:
        entry["esito"] = "errore"
        entry["errore"] = error
        return entry
    entry["tipo"] = turn.kind
    entry["esito"] = turn.outcome
    entry["risposta"] = turn.speech
    if turn.plan is not None:
        entry["piano"] = {
            "fonte": turn.plan.source,
            "azioni": [
                {
                    "dominio": a.domain,
                    "servizio": a.service,
                    "entita": list(a.entity_ids),
                    "parametri": dict(a.data),
                }
                for a in turn.plan.actions
            ],
            "ipotesi": list(turn.plan.assumptions),
        }
    if turn.decision is not None:
        entry["policy"] = {
            "decisione": turn.decision.outcome.value,
            "rischio": turn.decision.risk.label,
            "ragioni": list(turn.decision.reasons),
        }
    if turn.second_factor is not None:
        entry["secondo_fattore"] = turn.second_factor
    if turn.report is not None:
        entry["esecuzione"] = {
            "prova": turn.report.dry_run,
            "errore": turn.report.error,
            "entita": [
                {"entita": r.entity_id, "prima": r.before, "dopo": r.after, "verifica": r.status}
                for r in turn.report.results
            ],
        }
    if turn.fast_lane is not None:
        fast = turn.fast_lane
        entry["corsia_veloce"] = {
            "usata": fast.plan is not None,
            "intento": fast.intent,
            "motivo": fast.reason or None,
            "secondi": round(fast.elapsed, 3),
        }
    if turn.agent is not None:
        usage = turn.agent.usage
        entry["agente"] = {
            "modello": model,
            "secondi": round(turn.agent.elapsed, 2),
            "chiamate": usage.calls,
            "token": {
                "input": usage.input_tokens,
                "cache_letti": usage.cache_read_tokens,
                "cache_scritti": usage.cache_write_tokens,
                "output": usage.output_tokens,
            },
            "costo": usage.cost(model) if model else None,
            "strumenti": list(turn.agent.tools),
        }
    return entry
